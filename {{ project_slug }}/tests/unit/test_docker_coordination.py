"""Tests for pytest-run-scoped Docker Compose coordination."""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Generator, Sequence
from pathlib import Path
from unittest.mock import call, patch

import pytest
from pytest_docker.plugin import Services

import {{ project_slug }}.tests.conftest as test_conftest


def _project_name(testrun_uid: str) -> str:
    project_name: str = inspect.unwrap(test_conftest.docker_compose_project_name)(testrun_uid=testrun_uid)
    return project_name


def _services_generator(
    tmp_path_factory: pytest.TempPathFactory,
    project_name: str,
    *,
    docker_setup: str | Sequence[str] = "up --wait",
    docker_cleanup: str | Sequence[str] = "down --volumes",
) -> Generator[Services]:
    docker_services = inspect.unwrap(test_conftest.docker_services)
    services: Generator[Services] = docker_services(
        docker_compose_command="docker compose",
        docker_compose_file="docker-compose.yml",
        docker_compose_project_name=project_name,
        docker_setup=docker_setup,
        docker_cleanup=docker_cleanup,
        tmp_path_factory=tmp_path_factory,
    )
    return services


def _finish_services(generator: Generator[Services]) -> None:
    with pytest.raises(StopIteration):
        next(generator)


def _port_collision(command: str) -> RuntimeError:
    return RuntimeError(
        f'Command {command} returned 1: """Error response from daemon: '
        'driver failed programming external connectivity: bind: address already in use""".'
    )


def _set_basetemp(monkeypatch: pytest.MonkeyPatch, basetemp: Path) -> None:
    def getbasetemp(_factory: pytest.TempPathFactory, *, _numbered: bool = True) -> Path:
        return basetemp

    monkeypatch.setattr(pytest.TempPathFactory, "getbasetemp", getbasetemp)


def test_pytest_resolves_the_run_scoped_project_fixture(request: pytest.FixtureRequest, testrun_uid: str) -> None:
    # Ask pytest rather than calling the function, so a lost override that lets
    # pytest-docker's own fixture take over fails here.
    project_name = request.getfixturevalue("docker_compose_project_name")

    assert project_name == f"pytest_{hashlib.sha256(testrun_uid.encode('utf-8')).hexdigest()[:32]}"


def test_project_name_and_coordination_path_are_run_scoped(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = "Mixed Case run /with punctuation!"
    project_name = _project_name(run_id)
    expected_hash = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    assert project_name == f"pytest_{expected_hash[:32]}"
    assert re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project_name)
    assert _project_name(run_id) == project_name
    assert _project_name("another run") != project_name

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    mixed_basetemp = tmp_path / "MiXeD base with punctuation!"
    _set_basetemp(monkeypatch, mixed_basetemp)
    assert test_conftest._coordination_dir(tmp_path_factory, project_name) == mixed_basetemp / project_name

    run_root = tmp_path / "pytest-42"
    for worker_id in range(2):
        worker_basetemp = run_root / f"popen-gw{worker_id}"
        _set_basetemp(monkeypatch, worker_basetemp)
        monkeypatch.setenv("PYTEST_XDIST_WORKER", f"gw{worker_id}")
        assert test_conftest._coordination_dir(tmp_path_factory, project_name) == run_root / project_name


def test_stale_root_markers_do_not_skip_startup_or_touch_another_run(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    stale = {
        "docker_project_name.txt": "old-project",
        "docker_ready.txt": "ready",
        "docker_refcount.txt": "1",
        test_conftest.POSTGRES_PORT_FILENAME: "54321",
    }
    other_run = tmp_path / _project_name("another-run")
    other_run.mkdir()
    for filename, value in stale.items():
        (tmp_path / filename).write_text(value)
        (other_run / filename).write_text(value)

    project_name = _project_name("fresh-run")
    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        generator = _services_generator(tmp_path_factory, project_name)
        next(generator)
        current_run = tmp_path / project_name
        executor_class.return_value.execute.assert_called_once_with("up --wait")
        assert (current_run / "docker_ready.txt").read_text() == "ready"
        assert not (current_run / test_conftest.POSTGRES_PORT_FILENAME).exists()
        for filename, value in stale.items():
            assert (tmp_path / filename).read_text() == value
            assert (other_run / filename).read_text() == value
        _finish_services(generator)


def test_last_worker_cleans_markers_and_same_run_can_start_again(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name("overlapping-workers")
    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        first = _services_generator(tmp_path_factory, project_name, docker_setup=("up --wait", "ps"))
        second = _services_generator(tmp_path_factory, project_name, docker_setup=("up --wait", "ps"))
        next(first)
        next(second)
        ready_files = list(tmp_path.rglob("docker_ready.txt"))
        assert len(ready_files) == 1
        coordination_dir = ready_files[0].parent
        ready_file = coordination_dir / "docker_ready.txt"
        count_file = coordination_dir / "docker_refcount.txt"
        port_file = coordination_dir / test_conftest.POSTGRES_PORT_FILENAME
        port_file.write_text("54321")

        executor_class.return_value.execute.assert_has_calls([call("up --wait"), call("ps")])
        assert executor_class.return_value.execute.call_count == 2
        assert count_file.read_text() == "2"
        _finish_services(first)
        assert count_file.read_text() == "1"
        assert ready_file.exists()
        assert port_file.exists()
        assert executor_class.return_value.execute.call_count == 2

        _finish_services(second)
        assert not ready_file.exists()
        assert not count_file.exists()
        assert not port_file.exists()
        executor_class.return_value.execute.assert_has_calls([call("up --wait"), call("ps"), call("down --volumes")])

        again = _services_generator(tmp_path_factory, project_name, docker_setup=("up --wait", "ps"))
        next(again)
        assert count_file.read_text() == "1"
        assert not port_file.exists()
        assert executor_class.return_value.execute.call_count == 5
        _finish_services(again)


def test_failed_startup_can_retry_and_failed_cleanup_still_invalidates_markers(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name("failed-startup-run")
    coordination_dir = tmp_path / project_name
    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        executor_class.return_value.execute.side_effect = RuntimeError("setup failed")
        with pytest.raises(RuntimeError, match="setup failed"):
            next(_services_generator(tmp_path_factory, project_name))
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / "docker_refcount.txt").exists()
        assert not (coordination_dir / test_conftest.POSTGRES_PORT_FILENAME).exists()

        executor_class.return_value.execute.side_effect = None
        generator = _services_generator(tmp_path_factory, project_name)
        next(generator)
        port_file = coordination_dir / test_conftest.POSTGRES_PORT_FILENAME
        port_file.write_text("54321")
        cleanup_collision = _port_collision("down --volumes")
        executor_class.return_value.execute.side_effect = cleanup_collision
        with pytest.raises(RuntimeError, match="address already in use") as exc_info:
            next(generator)
        assert exc_info.value is cleanup_collision
        assert executor_class.return_value.execute.call_args_list.count(call("down --volumes")) == 1
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / "docker_refcount.txt").exists()
        assert not port_file.exists()


def test_setup_retries_up_collision_before_registering_workers(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name("retry-port-collision")
    coordination_dir = tmp_path / project_name
    setup_command = "up --build --wait"
    attempts = 0

    def execute(command: str) -> None:
        nonlocal attempts
        if command == setup_command:
            attempts += 1
            if attempts < 3:
                raise _port_collision(command)

    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        executor_class.return_value.execute.side_effect = execute
        first = _services_generator(
            tmp_path_factory,
            project_name,
            docker_setup=("config", setup_command, "ps"),
        )
        second = _services_generator(
            tmp_path_factory,
            project_name,
            docker_setup=("config", setup_command, "ps"),
        )

        next(first)
        calls = [call("config"), call(setup_command), call(setup_command), call(setup_command), call("ps")]
        assert executor_class.return_value.execute.call_args_list == calls
        assert (coordination_dir / "docker_ready.txt").read_text() == "ready"
        count_file = coordination_dir / "docker_refcount.txt"

        next(second)
        assert executor_class.return_value.execute.call_args_list == calls
        assert count_file.read_text() == "2"
        port_file = coordination_dir / test_conftest.POSTGRES_PORT_FILENAME
        port_file.write_text("54321")

        _finish_services(first)
        assert count_file.read_text() == "1"

        _finish_services(second)
        assert executor_class.return_value.execute.call_args_list == [*calls, call("down --volumes")]
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not count_file.exists()
        assert not port_file.exists()


def test_setup_collision_exhaustion_preserves_final_error_and_does_not_register_worker(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name("exhausted-port-collision")
    coordination_dir = tmp_path / project_name
    errors = [_port_collision("up --wait") for _ in range(3)]

    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        executor_class.return_value.execute.side_effect = errors
        generator = _services_generator(tmp_path_factory, project_name)
        with pytest.raises(RuntimeError, match="address already in use") as exc_info:
            next(generator)

        assert exc_info.value is errors[-1]
        assert executor_class.return_value.execute.call_args_list == [call("up --wait")] * len(errors)
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / "docker_refcount.txt").exists()
        assert not (coordination_dir / test_conftest.POSTGRES_PORT_FILENAME).exists()


@pytest.mark.parametrize(
    "case",
    [
        ("up --wait", RuntimeError("daemon unavailable"), "daemon unavailable", [call("up --wait")]),
        (("ps",), _port_collision("ps"), "address already in use", [call("ps")]),
        ((" ",), _port_collision(" "), "address already in use", [call(" ")]),
        (
            ("up --wait", "ps"),
            [_port_collision("up --wait"), None, RuntimeError("compose ps failed")],
            "compose ps failed",
            [call("up --wait"), call("up --wait"), call("ps")],
        ),
    ],
)
def test_setup_errors_propagate_without_registering_worker(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str | Sequence[str], Exception | list[Exception | None], str, list[object]],
) -> None:
    docker_setup, side_effect, expected_message, expected_calls = case
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name(f"setup-errors-{docker_setup!r}")

    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        executor_class.return_value.execute.side_effect = side_effect
        generator = _services_generator(tmp_path_factory, project_name, docker_setup=docker_setup)
        with pytest.raises(RuntimeError, match=expected_message):
            next(generator)

        assert executor_class.return_value.execute.call_args_list == expected_calls
        coordination_dir = tmp_path / project_name
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / "docker_refcount.txt").exists()


@pytest.mark.parametrize(
    "commands",
    [("up --wait", "down --volumes", True), ("", "", False)],
)
def test_service_run_without_database_url_needs_no_postgres_port_marker(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    commands: tuple[str, str, bool],
) -> None:
    docker_setup, docker_cleanup, commands_enabled = commands
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _set_basetemp(monkeypatch, tmp_path)
    project_name = _project_name("redis-only-run")
    coordination_dir = tmp_path / project_name
    with patch.object(test_conftest, "DockerComposeExecutor", autospec=True) as executor_class:
        generator = _services_generator(
            tmp_path_factory,
            project_name,
            docker_setup=docker_setup,
            docker_cleanup=docker_cleanup,
        )
        next(generator)
        assert (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / test_conftest.POSTGRES_PORT_FILENAME).exists()
        _finish_services(generator)
        if commands_enabled:
            executor_class.return_value.execute.assert_has_calls([call("up --wait"), call("down --volumes")])
        else:
            executor_class.return_value.execute.assert_not_called()
        assert not (coordination_dir / "docker_ready.txt").exists()
        assert not (coordination_dir / "docker_refcount.txt").exists()
