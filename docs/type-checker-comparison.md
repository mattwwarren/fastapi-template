# Type Checker Comparison: `ty` vs `mypy`

**Run date:** 2026-09-27
**`ty` pin:** `ty@0.0.84` (invoked via `uvx`, matching CI's `ty-check` job)
**`ty` invocation:** `uvx ty@0.0.84 check {{ project_slug }}/ --output-format concise`
**`mypy` invocation:** `uv run mypy {{ project_slug }}` (config: `pyproject.toml` `[tool.mypy]`, `mypy_path = "stubs"`, plus `[[tool.mypy.overrides]]` for `azure.*`/`google.*`/`socketio.*`)

**Raw results:**
- `ty`: 64 diagnostics (62 error, 2 warning) across 25 files
- `mypy`: `Success: no issues found in 109 source files` — 0 errors

No `[tool.ty]` config section exists in `pyproject.toml`. `ty` does not honor `mypy_path` or `[[tool.mypy.overrides]]`, which is the root cause of most of the divergence below.

Every `ty` finding was cross-checked against the file it flags to determine whether the line already carries a `mypy`-targeted `# type: ignore[...]` comment. That check is the split driver between the buckets below.

## Bucket (a): Real bugs mypy missed

2 root causes, 5 diagnostics. Not fixed in this PR — tracked for a follow-up ticket.

1. **`{{ project_slug }}/core/permissions.py:217-219`** (3 diagnostics) — `require_role()` is declared `-> object` (line 125) but actually returns the callable `_check_role`. `Depends(require_role(...))` fails against FastAPI's real `Depends(dependency: Callable[..., Any] | None = ...)` signature because `object` doesn't structurally satisfy `Callable[..., Any]`. Tightening the return annotation would be a legitimate no-ignore-needed fix, but is out of scope here.
   - Why `mypy` doesn't flag this is an open question — not fully isolated at triage time. This is a settled footnote for this ticket; a follow-up ticket may isolate the mechanism later. The triage recommendation below does not depend on the answer.
2. **`{{ project_slug }}/tests/fixtures/settings.py:102,106`** (2 diagnostics) — a hand-built `list[InitErrorDetails]` dict literal passed to `ValidationError.from_exception_data` includes a `"msg"` key that isn't part of pydantic-core's real `InitErrorDetails` TypedDict (`invalid-key: Unknown key "msg"`). Test-only, low severity, genuine drift from the real contract that mypy's default mode didn't catch.

## Bucket (b): `ty` false positives / config-portability gaps

52 diagnostics. Every one lands on a line that already carries a `mypy`-targeted `# type: ignore[...]` (or is a documented, accepted static-analysis limitation) — `ty` is independently re-discovering already-accepted decisions, not surfacing new risk. Three representative root causes:

1. **Local stub override not respected (`mypy_path`).** `stubs/slowapi/__init__.pyi:29` types `storage_options` as `Mapping[str, object] | None` for `mypy`. `ty` doesn't consume `mypy_path`, so it resolves against upstream `slowapi`'s real, narrower `str`-only annotation and flags the `dict[str, int]` call sites in `{{ project_slug }}/main.py:273` and `tests/unit/test_main_rate_limiting.py:96,142`.
2. **`[[tool.mypy.overrides]]` `ignore_missing_imports` not respected.** `{{ project_slug }}/core/storage_providers.py:96,99,104,106,107` import `azure.*`/`google.*`, suppressed for `mypy` via override blocks. `ty` has no equivalent config and reports `unresolved-import` on each.
3. **SQLModel metaclass `model_config` gap.** `{{ project_slug }}/models/{activity_log,document,membership,organization,shared,user}.py` (7 diagnostics) all do `model_config: ClassVar[ConfigDict] = ConfigDict(...)  # type: ignore[assignment]`. This is a known upstream SQLModel/`ty` gap — `sqlmodel/main.py:648` itself carries a `# ty: ignore[invalid-key]`.

Other pre-suppressed clusters in this bucket: `core/storage.py:192-274` (13, lazy-init `Settings | None` pattern), `api/organizations.py:79` / `users.py:95` (fastapi-pagination variance), `core/activity_logging.py:306,324`, `main.py:278` / `tests/unit/test_main_rate_limiting.py:150` (`add_exception_handler`), `tests/fixtures/settings.py:116`, `tests/conftest.py` (6), `tests/integration/test_race_conditions.py` (4), `tests/integration/test_migrations.py:35`, `tests/unit/test_storage_optional_deps.py:54`, and two narrow static-analysis limitations without literal pre-existing ignores: `core/tenants.py:163` (hasattr narrowing) and `db/retry.py:116` / `core/storage_providers.py:228` (PEP 612 ParamSpec edge case, 2 diagnostics each).

## Bucket (c): Style differences / stricter-by-default

7 diagnostics, no pre-existing suppression, low severity:

- `{{ project_slug }}/cache/decorator.py:51,108,121` — accesses `func.__name__` on a `Callable[..., object]`-typed parameter; every real call site passes a `def`/`async def`, so this never fails at runtime.
- `{{ project_slug }}/core/auth.py:533` and `tests/integration/test_realtime_e2e.py:341` — `warning[possibly-missing-submodule]` on `jwt.algorithms` / `socketio.exceptions`.
- `tests/unit/test_auth_unit.py:504,512` — deliberately passes the wrong type to exercise an error-handling path.

## Recommendation: keep parallel + non-blocking

1. 81% of `ty`'s findings (52/64) are not new information — they're known, already-accepted `mypy` suppressions resurfacing because `ty` (pinned pre-1.0 `ty@0.0.84`, no `[tool.ty]` config) doesn't honor `mypy`'s override mechanisms. Gating CI on `ty` today means re-litigating ~52 accepted decisions or writing a parallel suppression syntax for no new safety.
2. `ty` did surface 2 small, genuinely real, previously-unknown gaps (bucket a) — proof of some incremental value, but not yet "block the merge" maturity.
3. `ty` is explicitly version-pinned as a fast-moving pre-1.0 tool; worth revisiting after it reaches stable/1.0, or after `mypy_path`/overrides get ported to a `[tool.ty]` section.
4. "Scope-and-block" per directory isn't viable yet — every directory with `ty`-clean files still has at least one still-suppressed pattern elsewhere in it.
5. "Replace `mypy` entirely" is premature — `mypy` is the enforced zero-error gate today; `ty` currently produces more noise than signal without ported overrides.

This satisfies the ticket's three-way choice (parallel+non-blocking / scope-and-block / replace) with **keep parallel + non-blocking**. Current CI config (`ci.yml`'s `ty-check` job, `continue-on-error: true`) already implements this recommendation — no CI or config change is needed as part of this ticket.

## Follow-up

Ticket [#82](https://github.com/mattwwarren/fastapi-template/issues/82) fixed the two bucket-(a) findings below. The optional `[tool.ty]` configuration work remains deferred so this measurement isolates those fixes. The scheduled re-triage was due two calendar months after the 2026-09-27 report and was completed on 2026-12-21.

### Rerun (2026-12-21)

**Environment:** CPython 3.13.18, `mypy` 2.3.1, `ty` 0.0.84. Dependencies were synchronized with `uv sync --frozen`.

**Commands and raw results:**
- Before and after: `uv run mypy {{ project_slug }}` → `Success: no issues found in 112 source files` (0 errors).
- Before and after: `uv run --with ty==0.0.84 ty check {{ project_slug }}/ --output-format concise` → 66 diagnostics before (66 errors, 0 warnings) and 61 after (61 errors, 0 warnings). The non-zero `ty` exit is its reported diagnostics; CI runs the same pin and package scope with `continue-on-error: true`.

**Reconciled buckets:**
- Before: (a) 5, (b) 58, (c) 3, total 66.
- After: (a) 0, (b) 58, (c) 3, total 61.
- All five fixed diagnostics were the two ticket defects: three `Depends` argument errors from `require_role() -> object`, and two errors for passing an untyped dict with an unsupported `msg` key as `InitErrorDetails`. After the fix, neither path has those diagnostics. `Settings.model_construct(**fields)` still has its separate pre-existing bucket-(b) diagnostic in `tests/fixtures/settings.py`.
- No additional genuine bucket-(a) defect appeared in the rerun. The 58 bucket-(b) diagnostics remain known `mypy` suppressions, `mypy`-only configuration gaps, or documented checker limitations. The three bucket-(c) diagnostics remain the `Callable.__name__` accesses in `cache/decorator.py`; the previous report's findings in `core/auth.py`, `tests/integration/test_realtime_e2e.py` and `tests/unit/test_auth_unit.py` did not reproduce.

**Representative residual causes:**
1. `pyproject.toml` sets `mypy_path = "stubs"`; `stubs/slowapi/__init__.pyi:29` declares `storage_options: Mapping[str, object] | None`. `ty` does not use that mypy stub and reports three `dict[str, int]` calls against the upstream `str`-only signature.
2. The mypy overrides for optional `azure.*`, `google.*` and `opentelemetry.*` imports are not portable to `ty`: five unresolved imports remain in `core/storage_providers.py` and seven in `core/tracing.py`.
3. Seven SQLModel `model_config` assignments carry existing `# type: ignore[assignment]` comments for the metaclass typing gap. Other remaining clusters include `core/storage.py`'s lazy `Settings | None` access, FastAPI pagination variance, the `ParamSpec` cases in `db/retry.py` and `core/storage_providers.py`, and test-only Docker, migration and response-union types.

**All residual diagnostics (file:line — rule):**
- Bucket (b), 58: `api/organizations.py:86` and `api/users.py:93` — `invalid-return-type`; `core/activity_logging.py:283,301` — `invalid-assignment`; `core/storage.py:192,199,200,221,222,229 (2),247,248,255 (2),273,274` — `unresolved-attribute`; `core/storage_providers.py:96,99,104,106,107` — `unresolved-import`, `:228 (2)` — `invalid-type-form`; `core/tenants.py:163` — `invalid-return-type`; `core/tracing.py:20–26` — `unresolved-import`; `db/retry.py:116 (2)` — `invalid-type-form`; `main.py:288,293` — `invalid-argument-type`; `models/activity_log.py:79`, `models/document.py:113`, `models/membership.py:92`, `models/organization.py:66`, `models/shared.py:18,29`, `models/user.py:78` — `invalid-assignment`; `tests/conftest.py:413,427,461,470` — `unresolved-attribute`, `:665` — `invalid-argument-type`; `tests/fixtures/settings.py:117` — `invalid-argument-type`; `tests/integration/test_migrations.py:35` — `unresolved-attribute`; `tests/integration/test_race_conditions.py:73,135,215,283` — `unresolved-attribute`; `tests/unit/test_main_rate_limiting.py:96,142,150` — `invalid-argument-type`; `tests/unit/test_storage_optional_deps.py:54` — `unresolved-attribute`.
- Bucket (c), 3: `cache/decorator.py:51,108,121` — `unresolved-attribute` for `__name__` on `Callable` values.

**Recommendation:** keep `ty` parallel and non-blocking. The pinned run still reports 61 diagnostics after both newly identified defects are gone, while mypy remains clean. The CI step still says “Run ty (non-blocking)” and uses `continue-on-error: true`; `CLAUDE.md` also marks `ty` advisory and says known main-branch diagnostics do not block changes. Revisit the recommendation when `ty` reaches 1.0 or the mypy stub and override settings have equivalents in `[tool.ty]`.
