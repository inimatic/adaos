"""Core-owned test receipts for a restored, immutable whole Project.

Only source checks are reusable. Hub, data and runtime materialization admission
remain fresh checks of their effect owners; this receipt cannot replace them.
"""
from __future__ import annotations

from dataclasses import asdict
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable
from functools import partial
import hashlib
from importlib import metadata
import json
import logging
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

import yaml

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.skill.tests_runner import run_tests
from .project_source_sync import capture_project
from .storage import atomic_write_json, mutation_lock


class SourceValidationError(RuntimeError):
    code = "project_source_validation_failed"


class SourceValidationTestPlanMissing(SourceValidationError):
    code = "project_source_test_plan_missing"


class SourceValidationTestsFailed(SourceValidationError):
    code = "project_source_tests_failed"

    def __init__(self, receipt: dict):
        super().__init__("Frozen Project tests failed; retained source and test logs are available")
        self.receipt_digest = receipt["receipt_digest"]
        self.failed_suites = tuple(
            row["ref"] for row in receipt["packages"]
            if any(result["status"] == "failed" for result in row["results"])
        )


class SourceValidationTimeout(TimeoutError):
    code = "project_source_validation_timeout"


class SourceValidationUnavailable(RuntimeError):
    code = "project_source_validation_environment_unavailable"


class SourceValidationEnvironmentChanged(SourceValidationUnavailable):
    code = "project_source_validation_environment_changed"


_LOG = logging.getLogger(__name__)
_TEST_PROCESS_ENV: dict[str, str] | None = None
_TEST_DEPENDENCY_PATHS: tuple[str, ...] | None = None
_SUITE_OBSERVER: ContextVar[Callable[[str, int, int], None] | None] = ContextVar("source_test_suite_observer", default=None)


@contextmanager
def observe_source_test_suites(observer):
    token = _SUITE_OBSERVER.set(observer)
    try:
        yield
    finally:
        _SUITE_OBSERVER.reset(token)


def configure_source_validation_process() -> None:
    """Capture the Core process inputs before activation binds individual skills."""
    global _TEST_PROCESS_ENV, _TEST_DEPENDENCY_PATHS
    _TEST_PROCESS_ENV = dict(os.environ)
    _TEST_DEPENDENCY_PATHS = tuple(sys.path)


def _process_env() -> dict[str, str]:
    return dict(os.environ) if _TEST_PROCESS_ENV is None else _TEST_PROCESS_ENV


def _core_input_digest(source: Path) -> str:
    """ABI schemas, compiler rules, prompts and templates are executable inputs too."""
    from adaos.services.bootstrap_update import core_runtime_inputs
    core = hashlib.sha256()
    for path in sorted(core_runtime_inputs(source)):
        core.update(path.relative_to(source).as_posix().encode() + b'\0')
        with path.open('rb') as stream:
            core.update(hashlib.file_digest(stream, 'sha256').digest())
    return 'sha256:' + core.hexdigest()


def _dependency_inventory(distributions) -> list[list[str]]:
    """Fail with an actionable environment diagnostic, not an unknown outcome."""
    rows = []
    for distribution in distributions:
        try:
            info = distribution.metadata
            name = str(info.get("Name") or "").strip() if info is not None else ""
            version = str(distribution.version or "").strip() if name else ""
            if not name or not version:
                raise ValueError("missing distribution metadata")
        except (OSError, UnicodeError, TypeError, ValueError, AttributeError, KeyError) as exc:
            entry = Path(str(getattr(distribution, "_path", "") or "unknown distribution")).name[:160]
            raise SourceValidationUnavailable(
                f"Test environment has incomplete installed distribution metadata ({entry}). "
                "Restore the locked dependency environment and repeat qualification; the source checkpoint is retained."
            ) from exc
        rows.append([name, version])
    return sorted(rows)


def validation_environment(*, bind_core_inputs: bool = True) -> dict:
    """Bind test evidence to the selected execution environment.

    Core can be an editable checkout: its package version alone is insufficient.
    Do not retain environment values or credentials in an evidence receipt.
    """
    source = Path(__file__).resolve().parents[2]
    config = _process_env()
    distributions = (metadata.distributions() if _TEST_DEPENDENCY_PATHS is None
                     else metadata.distributions(path=_TEST_DEPENDENCY_PATHS))
    environment = {"schema": "adaos.project.source_test_environment.v1",
            "python": sys.version, "interpreter": sys.executable,
            "platform": platform.platform(),
            "dependencies": _dependency_inventory(distributions),
            "configuration_digest": canonical_payload_digest(config)}
    if bind_core_inputs:
        build_configuration = {}
        if source.parent.name == 'src':
            from adaos.services.bootstrap_update import core_build_inputs
            repo = source.parent.parent
            for path in core_build_inputs(repo):
                if path.is_file():
                    build_configuration[path.relative_to(repo).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        environment["core_digest"] = _core_input_digest(source)
        environment["core_build_configuration_digest"] = canonical_payload_digest(build_configuration)
    return environment


def _assert_environment(expected: dict, observed: dict, checkpoint: str) -> None:
    if observed != expected:
        changed = sorted(key for key in expected.keys() | observed.keys() if expected.get(key) != observed.get(key))
        _LOG.warning("Frozen Project validation inputs changed checkpoint=%s fields=%s", checkpoint, ",".join(changed))
        raise SourceValidationEnvironmentChanged(
            f"Core or test environment changed during validation; {checkpoint} not reusable")


def _cached_record(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):
        return {}


def _verified_package(row: dict, *, ref: str, identity_key: str, root: Path) -> bool:
    try:
        kind, name = ref.split(':')
        log = root / f'{kind}-{name}.log'
        return (row.get('ref') == ref and row.get('identity_digest') == identity_key
            and row.get('log') == log.name
            and log.resolve().is_relative_to(root.resolve())
            and row.get('receipt_digest') == canonical_payload_digest({
                k:v for k,v in row.items() if k not in {'receipt_digest','reused'}})
            and bool(row.get('results')) and all(result['status'] == 'passed' for result in row['results'])
            and hashlib.sha256(log.read_bytes()).hexdigest() == row.get('log_sha256'))
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return False


def validate_restored_project(*, workspace: Path, project_id: str,
                              snapshot_digest: str, state_root: Path,
                              timeout_seconds: int = 600,
                              max_wall_seconds: int = 3600,
                              published_release_digest: str | None = None) -> dict:
    """Run every owned test package with an inherited, bounded test allowance.

    A successful, unchanged full closure may be reused after restart. Failed,
    interrupted, missing or changed log receipts never authorize reuse.
    """
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 3600:
        raise ValueError("Source validation allowance must be 1..3600 seconds")
    if type(max_wall_seconds) is not int or not timeout_seconds <= max_wall_seconds <= 7200:
        raise ValueError("Whole-Project allowance must cover one test package and be at most 7200 seconds")
    workspace = Path(workspace)
    before = capture_project(workspace, project_id)
    if before.digest != snapshot_digest:
        raise SourceValidationError("Restored Project differs from validation basis")
    definition = yaml.safe_load(dict(before.entries)[f"projects/{project_id}/project.yaml"])
    members = [{"ref": "project:" + project_id}, *definition["components"]["owned"]]
    suites = [member for member in members if
              (workspace / (member["ref"].split(":")[0] + "s") /
               member["ref"].split(":")[1] / "tests").is_dir()]
    test_plan = {"schema": "adaos.project.test_plan.v1",
                 "suites": [member["ref"] for member in suites], "complete_suite": True}
    test_env = _process_env()
    observe_environment = validation_environment
    if published_release_digest is not None:
        observe_environment = partial(validation_environment, bind_core_inputs=False)
    identity = {"schema": "adaos.project.source_validation.v1", "project_id": project_id,
                "source_snapshot_digest": snapshot_digest, "test_plan": test_plan,
                "environment": observe_environment()}
    if published_release_digest is not None:
        identity["published_release_digest"] = published_release_digest
    key = canonical_payload_digest(identity).removeprefix("sha256:")
    root = Path(state_root) / "source-validation" / key
    receipt_path = root / "receipt.json"
    with mutation_lock(root.with_suffix(".lock"), timeout_s=3600):
        if receipt_path.is_file():
            receipt = _cached_record(receipt_path)
            unsigned = {k: v for k, v in receipt.items() if k != "receipt_digest"}
            if (receipt.get("receipt_digest") == canonical_payload_digest(unsigned)
                    and receipt.get("identity") == identity and receipt.get("status") == "passed"
                    and receipt.get('source_unchanged') is True
                    and isinstance(receipt.get('packages'),list)
                    and all(isinstance(row,dict) for row in receipt['packages'])
                    and sorted(str(row.get('ref','')) for row in receipt['packages'] if isinstance(row,dict))
                        == sorted(test_plan['suites'])
                    and receipt['packages']
                    and all(_verified_package(row,ref=row.get('ref',''),identity_key=key,root=root)
                            for row in receipt['packages'])):
                return {**receipt, "reused": True}
        rows = []
        deadline = time.monotonic() + max_wall_seconds
        for index, member in enumerate(suites, start=1):
            kind, name = member["ref"].split(":")
            component = workspace / (kind + "s") / name
            if not (component / "tests").is_dir():
                continue
            if observer := _SUITE_OBSERVER.get():
                observer(member["ref"], index, len(suites))
            log_name = f"{kind}-{name}.log"
            row_path = root / f"{kind}-{name}.json"
            if row_path.is_file():
                row = _cached_record(row_path)
                if _verified_package(row, ref=member['ref'], identity_key=key, root=root):
                    rows.append({**row, "reused": True})
                    continue
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise SourceValidationTimeout("Whole-Project test allowance exhausted; completed package receipts retained")
            try:
                results = run_tests(component, log_path=root / log_name,
                    interpreter=Path(sys.executable),
                    python_paths=[str(workspace), str(Path(__file__).resolve().parents[3])],
                    dev_mode=True, complete_suite=True, timeout_seconds=min(timeout_seconds, remaining),
                    base_env=test_env, extra_env={"ADAOS_DEV_DIR": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"},
                    skill_name=name if kind == "skill" else None)
            except subprocess.TimeoutExpired:
                raise SourceValidationTimeout("Frozen test package timed out; source and completed package receipts retained") from None
            except OSError:
                raise SourceValidationUnavailable("Frozen test process unavailable; inspect retained private logs") from None
            if capture_project(workspace, project_id).digest != before.digest:
                raise SourceValidationError("Test package changed its frozen source; its result cannot be reused")
            _assert_environment(identity['environment'], observe_environment(), "package result")
            row = {"ref": member["ref"], "identity_digest": key,
                   "results": [asdict(r) for r in results.values()], "log": log_name,
                   "log_sha256": hashlib.sha256((root / log_name).read_bytes()).hexdigest()}
            row["receipt_digest"] = canonical_payload_digest(row)
            atomic_write_json(row_path, row)
            rows.append(row)
        unchanged = capture_project(workspace, project_id).digest == before.digest
        _assert_environment(identity['environment'], observe_environment(), "aggregate")
        passed = (unchanged and bool(rows) and all(row["results"] and
                  all(r["status"] == "passed" for r in row["results"]) for row in rows))
        receipt = {"identity": identity, "status": "passed" if passed else "failed",
                   "source_unchanged": unchanged, "packages": rows,
                   "timeout_seconds": timeout_seconds, "max_wall_seconds": max_wall_seconds}
        receipt["receipt_digest"] = canonical_payload_digest(receipt)
        atomic_write_json(receipt_path, receipt)
        if not unchanged:
            raise SourceValidationError("Frozen Project source changed during validation")
        if any(result["status"] == "failed" for row in rows for result in row["results"]):
            raise SourceValidationTestsFailed(receipt)
        if not rows or any(not row["results"] for row in rows):
            raise SourceValidationTestPlanMissing("The frozen Project has no complete executable test plan")
        if not passed:
            raise SourceValidationUnavailable("A frozen test suite could not run; inspect its retained test log")
        return {**receipt, "reused": False}
