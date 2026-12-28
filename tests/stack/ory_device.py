#!/usr/bin/env python3
"""Run the companion mobile session scenario on a disposable Android emulator.

``ory_device.py run <stack directory> <mobile template>`` generates the app,
boots an emulator this run owns, trusts the run's certificate authority on it and
starts the companion's ``scripts/test-ory-session.mjs``. That script calls this
file again as its driver (``--device --action --stage``).

``ory_device.py warm <new directory> <mobile template>`` generates the same app and
builds it once, ahead of a run on a small machine: the companion limits its release
build to ten minutes, so the run must reuse dependencies and task outputs.

Needs ANDROID_HOME, JAVA_HOME, KVM, adb (from PATH, else the SDK's platform-tools)
and the ``SYSTEM_IMAGE`` below.
Credentials reach the device only on standard input; UI dumps are read in memory
and never written on the host.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType

from ory_stack import EDGE_HOST, Stack, clean_environment, executable, run

SYSTEM_IMAGE = "system-images;android-35;google_apis;x86_64"
STATE_VARIABLE = "ORY_GATE_STATE"
PACKAGE_PATTERN = re.compile(r"[a-z0-9_.]+")
NODE_PATTERN = re.compile(r"<node [^>]*>")
ATTRIBUTE_PATTERN = re.compile(r'([\w-]+)="([^"]*)"')
EMULATOR_PORTS = range(5554, 5682, 2)
BOOT_SECONDS = 420
UI_SECONDS = 60
SCENARIO_SECONDS = 1800
# Inside the caller's 3000 s limit, so teardown runs here before anyone kills this process.
RUN_SECONDS = 2700
TEARDOWN_SIGNALS = (signal.SIGALRM, signal.SIGTERM)
SHORT_SESSION_SECONDS = 40
NORMAL_SESSION = "24h"
DISABLED_MESSAGE = "Your account is disabled. Contact your administrator."
EXPECTED_PHASES = 14
# A cold build on four cores, which the companion's own limit does not allow for.
WARM_BUILD_SECONDS = 2400
# The Gradle arguments of the companion's release build, so the warmed outputs match its.
RELEASE_BUILD = (
    "--no-daemon",
    "-Dorg.gradle.jvmargs=-Xmx4g -XX:MaxMetaspaceSize=1g",
    f"-PreactNativeArchitectures={SYSTEM_IMAGE.rsplit(';', 1)[-1]}",
    "assembleRelease",
)
# Both live in the Gradle user home, the one place the companion's build shares with ours:
# its script passes no Gradle settings through.
BUILD_CACHE_SCRIPT = "init.d/ory-gate-build-cache.gradle"
BUILD_REPORT = "ory-gate-build-report.txt"
# The report of the build that first warmed the home. A cold build already counts some
# hits, between its own identical tasks, so only more than these proves reuse.
COLD_REPORT = "ory-gate-build-report.cold.txt"
# Turns the build cache on for every build and counts what the outer build reused.
BUILD_CACHE_INIT = f"""\
gradle.startParameter.buildCacheEnabled = true
if (gradle.parent == null) {{
    def started = System.currentTimeMillis()
    def outcomes = [:].withDefault {{ 0 }}
    gradle.taskGraph.afterTask {{ task ->
        synchronized (outcomes) {{ outcomes[task.state.skipMessage ?: "EXECUTED"] += 1 }}
    }}
    gradle.buildFinished {{
        def seconds = (System.currentTimeMillis() - started).intdiv(1000)
        new File(gradle.gradleUserHomeDir, "{BUILD_REPORT}").text =
            "from_cache=${{outcomes['FROM-CACHE']}} executed=${{outcomes['EXECUTED']}} seconds=${{seconds}}\\n"
    }}
}}
"""

# Android 14+ reads roots from the conscrypt APEX, inside each zygote's mount namespace.
TRUST_SCRIPT = """
set -e
store=/system/etc/security/cacerts
apex=/apex/com.android.conscrypt/cacerts
mkdir -p /data/local/tmp/gate-cacerts
cp $apex/* /data/local/tmp/gate-cacerts/
mount -t tmpfs tmpfs $store
cp /data/local/tmp/gate-cacerts/* $store/
cp /data/local/tmp/gate-ca.pem $store/{name}
chown root:root $store/*
chmod 644 $store/*
chcon u:object_r:system_file:s0 $store/*
printf '127.0.0.1 localhost\\n::1 ip6-localhost\\n127.0.0.1 {host}\\n' > /data/local/tmp/gate-hosts
chmod 644 /data/local/tmp/gate-hosts
chcon u:object_r:system_file:s0 /data/local/tmp/gate-hosts
mount -o bind /data/local/tmp/gate-hosts /system/etc/hosts
for pid in 1 $(pidof zygote64) $(pidof zygote); do
  nsenter --mount=/proc/$pid/ns/mnt -- mount --bind $store $apex
  nsenter --mount=/proc/$pid/ns/mnt -- mount -o bind /data/local/tmp/gate-hosts /system/etc/hosts || true
done
"""


class DeviceError(RuntimeError):
    """A device step failed; the message carries no runtime values."""


def android_environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    for name in ("ANDROID_HOME", "JAVA_HOME"):
        if not os.environ.get(name):
            msg = f"{name} must be set for the device gate"
            raise DeviceError(msg)
    environment = clean_environment(extra)
    environment["ANDROID_SDK_ROOT"] = environment["ANDROID_HOME"]
    # The companion's scripts call adb by name, and hosted runners leave it off PATH.
    # Appended, so an adb the host already provides stays the one everything uses.
    tools = Path(environment["ANDROID_HOME"]) / "platform-tools"
    environment["PATH"] = f"{environment['PATH']}{os.pathsep}{tools}"
    return environment


def adb_executable() -> str:
    """The adb on PATH, else the SDK's own: the same one the companion's scripts find."""
    return shutil.which("adb") or executable(str(Path(os.environ["ANDROID_HOME"]) / "platform-tools" / "adb"))


def gradle_home() -> Path:
    """Where the companion's build looks: it receives no GRADLE_USER_HOME, and Java takes
    the home directory from the account, not from HOME.
    """
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".gradle"


def _from_cache(report: Path) -> tuple[int, str]:
    summary = report.read_text(encoding="utf-8").strip() if report.is_file() else ""
    counted = re.match(r"from_cache=(\d+) ", summary)
    return (int(counted.group(1)) if counted else 0), summary or "no report"


def build_reuse(home: Path) -> str | None:
    """What the release build took from a warmed cache; ``None`` when nothing warmed this home.

    A warmed home whose build reused no more than the cold one fails: the next slow
    run would time out.
    """
    if not (home / BUILD_CACHE_SCRIPT).is_file():
        return None
    cold, _ = _from_cache(home / COLD_REPORT)
    reused, summary = _from_cache(home / BUILD_REPORT)
    if reused <= cold:
        msg = f"The release build reused nothing from the warmed Gradle home ({summary}; cold {cold})"
        raise DeviceError(msg)
    return f"{summary} cold_from_cache={cold}"


class Device:
    """One emulator, addressed only by the serial this run started."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.adb_path = adb_executable()

    def adb(self, *arguments: str, stdin: str | None = None, check: bool = True, timeout: float = 120) -> str:
        completed = subprocess.run(
            [self.adb_path, "-s", self.serial, *arguments],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check and completed.returncode != 0:
            msg = f"adb {arguments[0]} failed with exit code {completed.returncode}"
            raise DeviceError(msg)
        return completed.stdout

    def shell(self, script: str, *, check: bool = True) -> str:
        """Run a script fed on stdin, so its values never appear in host arguments."""
        return self.adb("shell", stdin=f"{script}\nexit $?\n", check=check)

    def nodes(self) -> list[dict[str, str]]:
        """Attributes of each node in the current UI dump, which stays in memory."""
        dump = self.adb("exec-out", "uiautomator", "dump", "/dev/tty", check=False)
        return [
            {name: html.unescape(value) for name, value in ATTRIBUTE_PATTERN.findall(node)}
            for node in NODE_PATTERN.findall(dump)
        ]

    def find(self, label: str) -> tuple[int, int] | None:
        for node in self.nodes():
            values = (node.get("text"), node.get("content-desc"), node.get("hint"))
            # Tab bar items are described as "<label>, tab, n of m".
            if label in values or node.get("content-desc", "").startswith(f"{label}, tab"):
                left, top, right, bottom = map(int, re.findall(r"\d+", node.get("bounds", "")))
                return (left + right) // 2, (top + bottom) // 2
        return None

    def wait_for(self, label: str) -> tuple[int, int]:
        deadline = time.monotonic() + UI_SECONDS
        while time.monotonic() < deadline:
            position = self.find(label)
            if position is not None:
                return position
            time.sleep(1)
        msg = f"The app never showed '{label}'"
        raise DeviceError(msg)

    def tap(self, label: str) -> None:
        x, y = self.wait_for(label)
        self.shell(f"input tap {x} {y}")

    def type_into(self, label: str, value: str) -> None:
        self.tap(label)
        self.shell(f"input text '{value}'")

    def launch(self, package: str) -> None:
        if not PACKAGE_PATTERN.fullmatch(package):
            msg = "Unexpected application id"
            raise DeviceError(msg)
        self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1 >/dev/null")


# ---------------------------------------------------------------------------
# Driver actions
# ---------------------------------------------------------------------------


class Driver:
    def __init__(self, device: Device, state: dict[str, object]) -> None:
        self.device = device
        self.state = state
        self.stack = Stack.load(Path(str(state["stack"])))
        self.package = str(state["package"])

    def _credentials(self, name: str) -> dict[str, str]:
        users = self.state["users"]
        assert isinstance(users, dict)
        return dict(users[name])

    def fresh_app(self) -> None:
        self.device.shell(f"pm clear {self.package} >/dev/null")
        self.device.launch(self.package)

    def submit_login(self, name: str) -> None:
        user = self._credentials(name)
        self.device.type_into("Email", user["email"])
        self.device.type_into("Password", user["password"])
        self.device.shell("input keyevent KEYCODE_ESCAPE")
        self.device.tap("Sign In")

    def sign_in(self) -> None:
        self.fresh_app()
        self.submit_login("member")
        self.device.wait_for("Settings")

    def sign_out(self) -> None:
        self.device.tap("Settings")
        self.device.tap("Sign Out")
        self.device.wait_for("Sign In")

    def disabled(self) -> None:
        self.fresh_app()
        self.submit_login("disabled")
        self.device.wait_for(DISABLED_MESSAGE)

    def expire(self) -> None:
        self.stack.recreate_kratos(session_lifespan=f"{SHORT_SESSION_SECONDS}s")
        self.sign_in()
        time.sleep(SHORT_SESSION_SECONDS + 5)

    def revoke(self) -> None:
        self.sign_in()
        identity = self._credentials("member")["identity_id"]
        result = self.stack.control("sessions", {"identity_id": identity, "revoke": True})
        if result["active"] != 0:
            msg = "Kratos kept an active session after revocation"
            raise DeviceError(msg)

    def logout_failure(self) -> None:
        self.stack.stop_kratos()
        try:
            self.sign_out()
        finally:
            self.stack.start_kratos()

    def perform(self, action: str, stage: str) -> None:
        steps: dict[tuple[str, str], Callable[[], object]] = {
            ("disabled", "prepare"): self.disabled,
            ("invited", "prepare"): self.sign_in,
            ("outage", "prepare"): self.stack.stop_kratos,
            ("recover", "prepare"): self.stack.start_kratos,
            ("expire", "prepare"): self.expire,
            ("expire", "verify"): lambda: self.stack.recreate_kratos(session_lifespan=NORMAL_SESSION),
            ("revoke", "prepare"): self.revoke,
            ("logout-failure", "prepare"): self.sign_in,
            ("logout-failure", "verify"): self.logout_failure,
            ("logout", "prepare"): self.sign_in,
            ("logout", "verify"): self.sign_out,
        }
        step = steps.get((action, stage))
        if step is not None:
            step()
        elif stage != "verify":
            msg = f"Unknown driver action {action}"
            raise DeviceError(msg)


def drive(arguments: argparse.Namespace) -> None:
    state = json.loads(Path(os.environ[STATE_VARIABLE]).read_text(encoding="utf-8"))
    if arguments.device != state["serial"]:
        msg = "The driver only touches the emulator this run started"
        raise DeviceError(msg)
    Driver(Device(arguments.device), state).perform(arguments.action, arguments.stage)
    print(f"ORY_GATE_DRIVER_PASS action={arguments.action} stage={arguments.stage}")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def generate_mobile(workdir: Path, source: Path) -> Path:
    """Clone, templatize and generate the Ory app; the source checkout is not touched."""
    clone, template, project = workdir / "mobile-source", workdir / "mobile-template", workdir / "mobile"
    environment = android_environment()
    run(["git", "clone", "--quiet", str(source), str(clone)], cwd=workdir, label="clone-mobile")
    run(["bash", "scripts/templatize.sh", str(template)], cwd=clone, env=environment, label="templatize-mobile")
    command = ["copier", "copy", str(template), str(project), "--defaults", "--trust"]
    for answer in (
        "project_name=Gate App",
        "auth_enabled=true",
        "auth_provider=ory",
        "use_mocks=false",
        "enable_eas=false",
    ):
        command.extend(("--data", answer))
    run(command, cwd=workdir, env=environment, label="generate-mobile")
    run(["npm", "install", "--no-audit", "--no-fund"], cwd=project, env=environment, label="mobile-install")
    return project


def start_emulator(workdir: Path) -> tuple[subprocess.Popen[bytes], str, str]:
    environment = android_environment({"ANDROID_AVD_HOME": str(workdir / "avd")})
    (workdir / "avd").mkdir()
    name = f"ory-gate-{uuid.uuid4().hex[:8]}"
    tools = Path(environment["ANDROID_HOME"])
    run(
        [
            str(tools / "cmdline-tools/latest/bin/avdmanager"),
            "create",
            "avd",
            "--name",
            name,
            "--package",
            SYSTEM_IMAGE,
            "--device",
            "pixel_6",
        ],
        cwd=workdir,
        env=environment,
        stdin="no\n",
        label="create-avd",
    )
    attached = run([adb_executable(), "devices"], cwd=workdir, env=environment, label="adb-devices")
    port = secrets.choice([item for item in EMULATOR_PORTS if f"emulator-{item}" not in attached])
    log = (workdir / "emulator.log").open("wb")
    process = subprocess.Popen(
        [
            str(tools / "emulator/emulator"),
            "-avd",
            name,
            "-port",
            str(port),
            "-no-window",
            "-no-audio",
            "-no-boot-anim",
            "-cores",
            "4",
            "-memory",
            "4096",
            "-no-snapshot",
            "-gpu",
            "swiftshader_indirect",
        ],
        env=environment,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    log.close()
    print(f"Started emulator avd={name} pid={process.pid} serial=emulator-{port} adb={adb_executable()}")
    return process, f"emulator-{port}", name


def wait_for_boot(process: subprocess.Popen[bytes], device: Device, name: str) -> None:
    """Wait for boot, then prove the serial is the emulator this run started before anyone changes it."""
    deadline = time.monotonic() + BOOT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            msg = "The emulator exited before it booted"
            raise DeviceError(msg)
        if device.adb("shell", "getprop", "sys.boot_completed", check=False).strip() == "1":
            # Another emulator may have taken the port, so the serial alone proves nothing.
            reported = device.adb("emu", "avd", "name", check=False).splitlines()
            if process.poll() is not None or reported[:1] != [name]:
                msg = "The serial does not belong to the emulator this run started"
                raise DeviceError(msg)
            return
        time.sleep(3)
    msg = "The emulator did not boot in time"
    raise DeviceError(msg)


def become_root(device: Device) -> None:
    """``adb root`` can fail while adbd is still settling after boot, so retry it."""
    deadline = time.monotonic() + UI_SECONDS
    while True:
        device.adb("root", check=False)
        device.adb("wait-for-device")
        if device.adb("shell", "id", "-u", check=False).strip() == "0":
            return
        if time.monotonic() > deadline:
            msg = "The emulator image did not grant root"
            raise DeviceError(msg)
        time.sleep(3)


def trust_and_route(device: Device, stack: Stack) -> None:
    """Trust the run's CA system-wide and send the gate hostname to the loopback edge."""
    become_root(device)
    openssl = executable("openssl")
    digest = subprocess.run(
        [openssl, "x509", "-in", str(stack.ca_file), "-subject_hash_old", "-noout"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    device.adb("push", str(stack.ca_file), "/data/local/tmp/gate-ca.pem")
    device.shell(TRUST_SCRIPT.format(name=f"{digest}.0", host=EDGE_HOST))
    for port in (stack.edge_port, stack.kratos_port):
        device.adb("reverse", f"tcp:{port}", f"tcp:{port}")


def provision_users(stack: Stack) -> dict[str, dict[str, str]]:
    member = {"email": f"device-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    created = stack.control("user", member | {"organizations": {f"Device {secrets.token_hex(4)}": "member"}})
    member |= {key: str(created[key]) for key in ("subject_id", "identity_id")}
    # Native denial: this subject keeps the API and loses only the reports service.
    stack.control("transition", member | {"service": "reports", "denied": True})
    disabled = {"email": f"device-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    stack.control("disabled", disabled)
    control = {"email": f"device-{secrets.token_hex(6)}@example.com", "password": secrets.token_urlsafe(24)}
    stack.control("user", control)
    return {"member": member, "disabled": disabled, "control": control}


def _receipts(stack: Stack) -> int:
    return int(str(stack.control("receipts", {})["receipts"]))


def scenario(stack: Stack, project: Path, device: Device) -> None:
    users = provision_users(stack)
    app = json.loads((project / "app.json").read_text(encoding="utf-8"))["expo"]
    state_path = stack.workdir / "device.json"
    state_path.touch(mode=0o600)
    state_path.write_text(
        json.dumps(
            {
                "stack": str(stack.workdir),
                "serial": device.serial,
                "package": app["android"]["package"],
                "users": users,
            }
        ),
        encoding="utf-8",
    )
    before = _receipts(stack)
    # Only the report of the build this run makes may vouch for the cache.
    (gradle_home() / BUILD_REPORT).unlink(missing_ok=True)
    environment = android_environment(
        {
            STATE_VARIABLE: str(state_path),
            "ORY_GATE_PROJECT": str(project),
            "ORY_GATE_DEVICE_SERIAL": device.serial,
            "ORY_GATE_DRIVER": str(Path(__file__).resolve()),
            "EXPO_PUBLIC_ORY_SDK_URL": stack.sdk_url,
            "EXPO_PUBLIC_API_URL": f"{stack.origin}/api",
            "ORY_GATE_EXPECTED_IDENTITY_ID": users["member"]["identity_id"],
            "ORY_GATE_PROTECTED_PATH": "/users",
            "ORY_GATE_DENIED_PATH": "/reports",
        }
    )
    # Metro caches transforms in TMPDIR with EXPO_PUBLIC_ values already inlined, so a
    # shared cache would build this run's app with another run's identity.
    scratch = tempfile.mkdtemp(prefix="metro-", dir=stack.workdir)
    environment["TMPDIR"] = scratch
    # The driver's interpreter must be this one, which has its dependencies.
    environment["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{environment['PATH']}"
    completed = subprocess.run(
        [executable("node"), str(stack.workdir / "mobile-source/scripts/test-ory-session.mjs")],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        timeout=SCENARIO_SECONDS,
        check=False,
    )
    print(completed.stdout)
    passes = completed.stdout.count("ORY_GATE_PASS phase=")
    if (
        completed.returncode != 0
        or passes != EXPECTED_PHASES
        or "ORY_GATE_SUMMARY result=pass" not in completed.stdout
    ):
        msg = f"The companion device scenario failed after {passes} of {EXPECTED_PHASES} phases"
        raise DeviceError(msg)
    reuse = build_reuse(gradle_home())
    if reuse is not None:
        print(f"ORY_GATE_BUILD {reuse}")
    denied_receipts = _receipts(stack) - before
    control = stack.control("reports_control", users["control"])["receipts_added"]
    print(f"ORY_GATE_RECEIPTS denied_subject={denied_receipts} allowed_control={control}")
    if denied_receipts != 0 or control != 1:
        msg = "Reports receipts do not show a denied subject and an allowed control"
        raise DeviceError(msg)


def warm(workdir: Path, mobile_source: Path) -> None:
    """Build the app the gate will generate, filling the Gradle home it will build with."""
    script = gradle_home() / BUILD_CACHE_SCRIPT
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(BUILD_CACHE_INIT, encoding="utf-8")
    workdir.mkdir(mode=0o700, parents=True, exist_ok=False)
    project = generate_mobile(workdir, mobile_source)
    environment = android_environment(
        {"CI": "1", "EXPO_NO_TELEMETRY": "1", "EXPO_PUBLIC_AUTH_PROVIDER": "ory", "EXPO_PUBLIC_USE_MOCKS": "false"}
    )
    expo = str(project / "node_modules/.bin/expo")
    run([expo, "prebuild", "--platform", "android", "--no-install"], cwd=project, env=environment, label="prebuild")
    # No credential exists yet, so the build's own output can stay in the log.
    subprocess.run(
        [executable("bash"), "./gradlew", *RELEASE_BUILD],
        cwd=project / "android",
        env=environment,
        check=True,
        timeout=WARM_BUILD_SECONDS,
    )
    report = gradle_home() / BUILD_REPORT
    print(f"ORY_GATE_WARMED {report.read_text(encoding='utf-8').strip()}")
    # Written once: warming again starts warm, and would hide what a cold build counts.
    if not (gradle_home() / COLD_REPORT).exists():
        shutil.copyfile(report, gradle_home() / COLD_REPORT)
    # The outputs live on in the Gradle home; the project only takes disk the emulator needs.
    shutil.rmtree(workdir)


def interrupted(signum: int, _frame: FrameType | None) -> None:
    msg = f"The device gate was stopped by {signal.Signals(signum).name}"
    raise DeviceError(msg)


def teardown(process: subprocess.Popen[bytes], device: Device, name: str, workdir: Path, *, owned: bool) -> None:
    """Stop the emulator this run started and delete its AVD; one failed step never skips the next."""
    for handled in TEARDOWN_SIGNALS:
        signal.signal(handled, signal.SIG_IGN)
    signal.alarm(0)
    (workdir / "device.json").unlink(missing_ok=True)
    # Only a proven serial is told to shut down; otherwise stop just our own process.
    if owned:
        with contextlib.suppress(subprocess.TimeoutExpired):
            device.adb("emu", "kill", check=False)
    else:
        process.terminate()
    try:
        process.wait(timeout=90)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=30)
    environment = android_environment({"ANDROID_AVD_HOME": str(workdir / "avd")})
    manager = Path(environment["ANDROID_HOME"]) / "cmdline-tools/latest/bin/avdmanager"
    run([str(manager), "delete", "avd", "--name", name], cwd=workdir, env=environment, label="delete-avd")
    print(f"Removed emulator serial={device.serial} avd={name}")


def run_gate(stack_directory: Path, mobile_source: Path) -> None:
    for handled in TEARDOWN_SIGNALS:
        signal.signal(handled, interrupted)
    signal.alarm(RUN_SECONDS)
    stack = Stack.load(stack_directory)
    project = generate_mobile(stack.workdir, mobile_source)
    process, serial, name = start_emulator(stack.workdir)
    device = Device(serial)
    owned = False
    try:
        wait_for_boot(process, device, name)
        owned = True
        trust_and_route(device, stack)
        scenario(stack, project, device)
    finally:
        teardown(process, device, name, stack.workdir, owned=owned)


def main() -> None:
    parser = argparse.ArgumentParser()
    if sys.argv[1:2] == ["warm"]:
        parser.add_argument("command")
        parser.add_argument("directory", type=Path)
        parser.add_argument("mobile", type=Path)
        arguments = parser.parse_args()
        warm(arguments.directory.resolve(), arguments.mobile.resolve())
        return
    if sys.argv[1:2] == ["run"]:
        parser.add_argument("command")
        parser.add_argument("stack", type=Path)
        parser.add_argument("mobile", type=Path)
        arguments = parser.parse_args()
        run_gate(arguments.stack, arguments.mobile)
        return
    for name in ("--device", "--action", "--stage"):
        parser.add_argument(name, required=True)
    drive(parser.parse_args())


if __name__ == "__main__":
    main()
