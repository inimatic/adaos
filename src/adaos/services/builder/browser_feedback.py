from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from adaos.apps.cli.active_control import (
    resolve_control_base_url,
    resolve_control_token,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.core_update_policy import current_env_type
from adaos.services.log_redaction import redact_log_text, redact_log_value
from adaos.services.zone_directory import configured_replica
from adaos.services.zone_hosts import CANONICAL_ZONE_IDS, zone_public_base_url

BROWSER_FEEDBACK_SCHEMA = "adaos.builder.browser_feedback_receipt.v1"


def _admitted_platform_api_origins() -> list[str]:
    """Return platform authorities admitted by static placement or signed directory."""
    origins = {zone_public_base_url(zone_id) for zone_id in CANONICAL_ZONE_IDS}
    replica = configured_replica()
    if replica is not None:
        try:
            origins.update(
                str(zone["apiBase"]).rstrip("/")
                for zone in replica.snapshot()["zones"]
                if zone["state"] != "disabled"
            )
        except (KeyError, TypeError, ValueError):
            # A stale directory never expands the browser verifier's authority set.
            pass
    return sorted(origins)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def browser_feedback_unavailable_reason(env_type: str) -> str | None:
    if env_type != "dev":
        return "browser_feedback_is_dev_only"
    if str(os.getenv("ADAOS_BUILDER_BROWSER_FEEDBACK") or "1").strip().lower() in {"0", "false", "no", "off"}:
        return "browser_feedback_disabled"
    return None


def _digest_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _file_digest(path: Path) -> str | None:
    try:
        return _digest_bytes(path.read_bytes())
    except OSError:
        return None


_LOADED_OWNER_DIGEST = _file_digest(Path(__file__))


def _verifier_snapshot(script_path: Path, *, loaded_owner: bool = False) -> dict[str, Any]:
    return {'python_owner': _LOADED_OWNER_DIGEST if loaded_owner else _file_digest(Path(__file__)),
            'registered_profiles': _file_digest(Path(__file__).with_name('journey_profiles.py')),
            'performance_profiles': _file_digest(Path(__file__).resolve().parents[2] / 'abi/browser-performance-profiles.v1.json'),
            'failure_normalizer': _file_digest(Path(__file__).with_name('browser_failure_analysis.py')),
            'constraint_analyzer': _file_digest(Path(__file__).with_name('failure_analysis.py')),
            'browser_runner': _file_digest(script_path),
            **{name: _file_digest(script_path.parent / name)
               for name in ('controlled-faults.mjs', 'diagnostic-redaction.mjs', 'browser-performance.mjs',
                            'browser-data-readiness.mjs', 'form-contract-probe.mjs')}}


def _implementation_snapshot(paths: Sequence[Path]) -> dict[str, Any]:
    """Hash executable inputs, excluding mutable Builder journals and records."""
    ignored = {'.git', '.runtime', '__pycache__', 'node_modules', 'data', 'internal', 'ui_revisions'}
    result = {}
    for index, root in enumerate(paths):
        root = Path(root)
        if not root.exists():
            result[f'{index}/<missing>'] = None
            continue
        candidates = [root] if root.is_file() else root.rglob('*')
        for path in candidates:
            relative = path.relative_to(root) if root.is_dir() else Path(path.name)
            if (path.is_file() and not ignored.intersection(relative.parts)
                    and path.name not in {'prompt_state.json', 'prototype.brief.json'}
                    and path.suffix in {'.py','.json','.yaml','.yml','.mjs','.js','.ts','.css','.html'}):
                result[f'{index}/{relative.as_posix()}'] = _file_digest(path)
    return result


def _safe_token(value: Any, *, fallback: str = "candidate") -> str:
    token = "".join(
        character if character.isalnum() or character in {"-", "_", "."} else "_"
        for character in str(value or "").strip()
    ).strip("._")
    return token[:120] or fallback


def _next_attempt(parent: Path) -> tuple[int, Path]:
    attempt = 1
    while (parent / f"attempt-{attempt:02d}").exists():
        attempt += 1
    return attempt, parent / f"attempt-{attempt:02d}"


def _git_revision(path: Path) -> str | None:
    if not (path / ".git").exists():
        return None
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
    )
    revision = completed.stdout.strip()
    return revision if completed.returncode == 0 and revision else None


def _record_editor_workflows(source: Path) -> list[dict[str, str | None]]:
    """Describe bounded CRUD journeys for accepted record editors.

    A fresh installation is allowed to have an empty collection.  In that case
    a row action cannot be exercised until the browser journey creates a
    disposable record through the application's own create command.  Returning
    the related create/delete commands lets the trusted browser runner do that
    without seeding application storage or inventing an out-of-band write.
    """

    root = source if source.is_dir() else source.parent
    semantic_path = root / "semantic.webui.json"
    try:
        document = json.loads(semantic_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    commands = [
        item
        for item in document.get("commands") or []
        if isinstance(item, Mapping)
    ]
    editor_primaries = {
        (str(item.get("view_ref") or ""), str(item.get("kind") or ""))
        for item in commands
        if str((item.get("exposure") or {}).get("placement") or "")
        == "editor_primary"
    }
    views = [
        item
        for item in document.get("views") or []
        if isinstance(item, Mapping)
    ]
    view_resources = {
        str(item.get("id") or "").strip(): str(item.get("resource_ref") or "").strip()
        for item in views
        if str(item.get("id") or "").strip()
    }
    collection_views = {
        str(item.get("resource_ref") or "").strip(): str(item.get("id") or "").strip()
        for item in views
        if str(item.get("resource_ref") or "").strip()
        and str(item.get("role") or "").strip() == "collection"
    }
    result: list[dict[str, str | None]] = []
    for item in commands:
        command_id = str(item.get("id") or "").strip()
        exposure = item.get("exposure") or {}
        signature = (
            str(item.get("view_ref") or ""),
            str(item.get("kind") or ""),
        )
        if (
            command_id
            and "," not in command_id
            and ":" not in command_id
            and str(exposure.get("placement") or "") == "row_action"
            and signature in editor_primaries
        ):
            view_ref = str(item.get("view_ref") or "").strip()
            related = [
                candidate
                for candidate in commands
                if str(candidate.get("view_ref") or "").strip() == view_ref
            ]

            def related_command(placement: str, kind: str) -> str | None:
                return next(
                    (
                        str(candidate.get("id") or "").strip()
                        for candidate in related
                        if str((candidate.get("exposure") or {}).get("placement") or "").strip()
                        == placement
                        and str(candidate.get("kind") or "").strip() == kind
                        and str(candidate.get("id") or "").strip()
                    ),
                    None,
                )

            resource_ref = view_resources.get(view_ref, "")
            result.append(
                {
                    "open_command": command_id,
                    "create_command": related_command("collection_header", "create"),
                    "delete_command": related_command("editor_danger", "delete"),
                    "collection_view_ref": collection_views.get(resource_ref) or None,
                }
            )
    unique: dict[str, dict[str, str | None]] = {}
    for item in result:
        unique.setdefault(str(item["open_command"]), item)
    return list(unique.values())[:3]


def _record_editor_commands(source: Path) -> list[str]:
    """Return bounded, non-mutating row commands that only open record editors."""

    return [
        str(item["open_command"])
        for item in _record_editor_workflows(source)
    ]


def _local_stack_navigation(source: Path) -> list[dict[str, Any]]:
    """Admit page-switching controls without authorizing arbitrary commands."""
    try:
        document = json.loads(source.read_text(encoding="utf-8-sig"))
        if (document.get("uiQualification") or {}).get("captureLocalNavigation") is not True:
            return []
        roots = document["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return []

    def safe_id(value):
        return str(value or "") if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", str(value or "")) else ""

    result = []
    for widget in roots if isinstance(roots, list) else []:
        if not isinstance(widget, dict) or widget.get("type") != "navigation.tabs":
            continue
        inputs = widget.get("inputs") or {}
        widget_id, area = safe_id(widget.get("id")), safe_id(widget.get("area"))
        if not widget_id or not area or not isinstance(inputs, dict) or inputs.get("variant") != "stack":
            continue
        state = inputs.get("selectedStateKey")
        actions = widget.get("actions") or []
        commands = []
        for button in inputs.get("buttons") or []:
            if not isinstance(button, dict):
                continue
            command = safe_id(button.get("id"))
            triggers = {"click", f"click:{command}"}
            matching = [action for action in actions if isinstance(action, dict) and action.get("on") in triggers]
            if command and matching and state and all(
                action.get("type") == "updateState" and not action.get("followups")
                for action in matching
            ) and any((action.get("params") or {}).get(state) == command for action in matching):
                commands.append(command)
        if commands:
            result.append({"widget_id": widget_id, "area": area, "commands": commands[:6]})
    return result[:2]


@dataclass(slots=True)
class BuilderBrowserFeedbackService:
    """Observe one materialized DEV candidate before Forge checkpoints exist."""

    state_dir: Path
    repo_root: Path
    command_runner: Callable[..., Any] = subprocess.run
    client_url: str = "http://127.0.0.1:8100/"
    # The process covers two separately navigated viewports, their initial
    # authoritative reads, interactions and trace export.
    timeout_seconds: int = 360
    client_source_root: Path | None = None
    performance_profile: str = "strict"

    def __post_init__(self) -> None:
        if self.performance_profile not in {"strict", "shared_local"}:
            raise ValueError("Unknown operator browser performance profile")

    @property
    def root(self) -> Path:
        path = Path(self.state_dir) / "builder" / "browser_feedback"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def script_path(self) -> Path:
        return Path(self.repo_root) / "e2e" / "stand" / "browser" / "builder-candidate-feedback.mjs"

    def evaluate(
        self,
        *,
        scenario_id: str,
        webspace_id: str,
        subnet_id: str,
        task_id: str,
        source_path: Path,
        context_packet_digest: str | None = None,
        runtime_url: str | None = None,
        space_kind: str = "development",
        require_materialization_identity: bool = False,
        expected_materialization_identity: Mapping[str, Any] | None = None,
        capture_only: bool = False,
        implementation_paths: Sequence[Path] = (),
        change: Mapping[str, Any] | None = None,
        source_message_ids: Sequence[str] = (),
        form_contract: Mapping[str, Any] | None = None,
        form_checks: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        env_type = current_env_type()
        planned = {form["ref"] for form in form_contract["forms"] if form["browser"]} if form_contract else set()
        if len(form_checks) != len(planned) or {check["ref"] for check in form_checks} != planned:
            raise ValueError("Browser checks do not cover the admitted Automation form journeys")
        if planned and (not require_materialization_identity or capture_only):
            raise ValueError("Required form journeys need exact candidate materialization")
        if reason := browser_feedback_unavailable_reason(env_type):
            return {
                "schema": BROWSER_FEEDBACK_SCHEMA,
                "ok": not planned,
                "status": "failed" if planned else "skipped",
                "reason": reason,
                "env_type": env_type,
            }

        scenario = _safe_token(scenario_id)
        webspace = str(webspace_id or "").strip()
        subnet = str(subnet_id or "").strip()
        normalized_space_kind = str(space_kind or "").strip().lower()
        task = _safe_token(task_id, fallback=f"scenario-{scenario}")
        if not webspace or not subnet:
            raise ValueError("browser feedback requires webspace_id and subnet_id")
        if normalized_space_kind not in {"development", "workspace"}:
            raise ValueError("browser feedback space_kind must be development or workspace")
        if not self.script_path.is_file():
            raise RuntimeError(f"browser feedback script is missing: {self.script_path}")

        source = Path(source_path)
        webui_path = source / "webui.json" if source.is_dir() else source
        if not webui_path.is_file():
            raise RuntimeError(f"candidate WebUI is missing: {webui_path}")
        source_digest = _file_digest(webui_path)
        verifier_before = _verifier_snapshot(self.script_path, loaded_owner=True)
        implementation_roots = [webui_path.parent, *implementation_paths]
        implementation_before = _implementation_snapshot(implementation_roots)
        semantic_digest = _file_digest(webui_path.parent / "semantic.webui.json")
        expected_materialization = {}
        if require_materialization_identity or capture_only:
            identity = dict(expected_materialization_identity or {})
            expected_revision = str(identity.get("revision") or "") if capture_only else str(task_id)
            if (not expected_revision or identity.get("revision") != expected_revision
                    or not identity.get("source_fingerprint")):
                raise ValueError("Browser gate requires the trusted materialization owner's exact revision and fingerprint")
            expected_materialization = {key: identity[key] for key in ("revision", "source_fingerprint")}
        record_editor_workflows = [] if capture_only else _record_editor_workflows(source)
        local_stack_navigation = [] if capture_only else _local_stack_navigation(webui_path)
        record_editor_commands = [
            str(item["open_command"]) for item in record_editor_workflows
        ]
        attempt, output = _next_attempt(self.root / task)
        output.mkdir(parents=True, exist_ok=False)
        verification_specs = [
            {'constraint_id': identity, 'kind': 'browser_postcondition', 'expected': expected}
            for identity, expected in (
                ('browser.source_unchanged', implementation_before),
                ('browser.materialization_exact', expected_materialization),
                ('browser.data_authority', 'Every observed runtime data source settles authoritatively'),
                ('browser.runner_checks', 'No runner failure; browser process exits successfully'),
                ('browser.wide_compact', ['wide', 'compact']))]
        if form_checks:
            verification_specs.append({'constraint_id': 'browser.accepted_dialog_forms', 'kind': 'browser_postcondition',
                'expected': {'contract_id': form_contract['contract_id'], 'refs': sorted(planned),
                             'layouts': ['wide', 'compact'], 'boundary': 'controlled_skill_response'}})
        atomic_write_json(output / 'verification-spec.json', {'specifications': verification_specs,
            'scope': 'Generic browser gate; complete application journey requires its own specifications'})

        control_url = str(runtime_url or resolve_control_base_url(prefer_local=True)).rstrip("/")
        token = resolve_control_token(base_url=control_url)
        env = {
            **{key: value for key, value in os.environ.items() if not key.startswith("ADAOS_E2E_")},
            "ENV_TYPE": "dev",
            "ADAOS_E2E_SCENARIO_ID": scenario,
            "ADAOS_E2E_WEBSPACE_ID": webspace,
            "ADAOS_E2E_SPACE_KIND": normalized_space_kind,
            "ADAOS_E2E_SUBNET_ID": subnet,
            "ADAOS_E2E_HUB_TOKEN": token,
            "ADAOS_E2E_HUB_URL": control_url,
            "ADAOS_E2E_PLATFORM_API_ORIGINS": json.dumps(
                _admitted_platform_api_origins(),
                separators=(",", ":"),
            ),
            "ADAOS_E2E_CLIENT_URL": str(self.client_url),
            # Replace inherited candidate/test variables with the Core owner's
            # admitted named profile. Candidates cannot supply numeric budgets.
            "ADAOS_E2E_PERFORMANCE_PROFILE": self.performance_profile,
            "ADAOS_E2E_OUTPUT": str(output),
            "ADAOS_E2E_SOURCE_DIGEST": str(source_digest or ""),
            "ADAOS_E2E_EXPECTED_MATERIALIZATION": json.dumps(expected_materialization),
            "ADAOS_E2E_CAPTURE_ONLY": "1" if capture_only else "0",
            "ADAOS_E2E_TIMEOUT_MS": str(max(30, int(self.timeout_seconds)) * 1000),
            "ADAOS_E2E_COMMAND_SEQUENCE": ",".join(record_editor_commands),
            "ADAOS_E2E_RECORD_EDITOR_COMMANDS": ",".join(record_editor_commands),
            "ADAOS_E2E_LOCAL_STACK_NAVIGATION": json.dumps(local_stack_navigation),
            "ADAOS_E2E_FORM_CONTRACT": json.dumps({"contract_id": form_contract["contract_id"], "checks": list(form_checks)}
                                                   if form_contract else None),
            "ADAOS_E2E_RECORD_EDITOR_WORKFLOWS": json.dumps(
                record_editor_workflows,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        }
        from .journey_profiles import automatic_profile_for
        profile = automatic_profile_for(scenario)
        env['ADAOS_E2E_REQUIRED_INITIAL_DATA_WIDGETS'] = json.dumps(list(profile.initial_data_widgets) if profile else [])
        log_path = output / "browser.log"
        timed_out = False
        try:
            completed = self.command_runner(
                ["node", str(self.script_path)],
                cwd=Path(self.repo_root),
                env=env,
                capture_output=True,
                check=False,
                text=True,
                encoding="utf-8",
                timeout=max(30, int(self.timeout_seconds)),
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
            stdout = str(getattr(completed, "stdout", "") or "")
            stderr = str(getattr(completed, "stderr", "") or "")
            exit_code = int(getattr(completed, "returncode", 1))
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            stdout = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else str(exc.stdout or "")
            )
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else str(exc.stderr or "")
            )
        log_path.write_text(redact_log_text(stdout + stderr), encoding="utf-8")

        report_path = output / "report.json"
        try:
            report = redact_log_value(json.loads(report_path.read_text(encoding="utf-8")))
            atomic_write_json(report_path, report)
        except (OSError, json.JSONDecodeError):
            report = {
                "schema": "adaos.builder.browser_feedback.v1",
                "passed": False,
                "samples": [],
                "failure": "browser_feedback_timeout" if timed_out else "browser_feedback_report_missing",
            }

        source_unchanged = (_file_digest(webui_path) == source_digest
            and _file_digest(webui_path.parent / "semantic.webui.json") == semantic_digest
            and _implementation_snapshot(implementation_roots) == implementation_before)
        verifier_after = _verifier_snapshot(self.script_path)
        verifier_unchanged = verifier_before == verifier_after and all(verifier_before.values())
        if not verifier_unchanged:
            report['passed'] = False
            report['failure'] = 'browser_verifier_changed_during_observation'
            atomic_write_json(report_path, report)
        if not source_unchanged:
            report["passed"] = False
            report["failure"] = "candidate_changed_during_browser_observation"
            atomic_write_json(report_path, report)
        materialization_samples = report.get("samples") or []
        materialization_exact = bool(expected_materialization) and len(materialization_samples) == 2 and all(
            isinstance(sample, Mapping) and all(
                dict(sample.get("observed_materialization") or {}).get(key) == value
                for key, value in expected_materialization.items()) for sample in materialization_samples)
        if expected_materialization:
            observed_materializations = [
                dict(sample.get("observed_materialization") or {})
                for sample in materialization_samples
                if isinstance(sample, Mapping)
                and isinstance(sample.get("observed_materialization"), Mapping)
                and sample.get("observed_materialization")
            ]
            if any(
                any(observed.get(key) != value for key, value in expected_materialization.items())
                for observed in observed_materializations
            ):
                report["passed"] = False
                report["failure"] = "browser_materialization_identity_mismatch"
                atomic_write_json(report_path, report)
            elif report.get("passed") and not materialization_exact:
                report["passed"] = False
                report["failure"] = "browser_materialization_not_observed"
                atomic_write_json(report_path, report)

        evidence: list[dict[str, Any]] = []
        for path in sorted(output.iterdir()):
            if not path.is_file():
                continue
            evidence.append(
                {
                    "name": path.name,
                    "path": path.resolve().as_posix(),
                    "sha256": _file_digest(path),
                    "bytes": path.stat().st_size,
                    "media_type": "application/zip" if path.suffix.lower() == '.zip' else "image/png" if path.suffix.lower() == ".png" else "application/json"
                    if path.suffix.lower() == ".json"
                    else "text/plain",
                    'visibility': 'private_local' if path.suffix.lower() == '.zip' else 'local_qualification',
                }
            )

        abi_path = Path(self.repo_root) / "src" / "adaos" / "abi" / "webui.v1.schema.json"
        catalog_path = (
            Path(self.repo_root) / "src" / "adaos" / "abi" / "ui.capability_catalog.v1.json"
        )
        client_path = self.client_source_root or (Path(self.repo_root) / "src" / "adaos" / "integrations" / "adaos-client")
        samples = [
            item for item in report.get("samples") or [] if isinstance(item, Mapping)
        ]
        form_journeys_passed = None
        if form_checks:
            expected_forms = {check["ref"] for check in form_checks}
            observed_layouts = set()
            for sample in samples:
                observed = sample.get("form_contract_checks") or []
                passed_forms = {item.get("ref") for item in observed if isinstance(item, Mapping)
                                and item.get("status") == "passed" and item.get("boundary") == "controlled_skill_response"}
                if (sample.get("form_contract_id") == form_contract["contract_id"]
                        and len(observed) == len(expected_forms) and passed_forms == expected_forms):
                    observed_layouts.add(sample.get("layout"))
            form_journeys_passed = observed_layouts == {"wide", "compact"}
            if not form_journeys_passed:
                report["passed"] = False
                report.setdefault("failure", "required_form_journey_unverified")
        authoritative_data_settled = bool(samples) and all(
            item.get("authoritative_data_settled") is True for item in samples
        )
        if bool(report.get("passed")) and not authoritative_data_settled:
            report["passed"] = False
            report["failure"] = "authoritative_data_not_settled"
        passed = (
            bool(report.get("passed"))
            and authoritative_data_settled
            and exit_code == 0
        )
        application_journey = None
        from .journey_profiles import automatic_profile_for, evaluate_registered_application
        if passed and not capture_only and automatic_profile_for(scenario) is not None:
            application_journey = evaluate_registered_application(repo_root=self.repo_root, scenario_id=scenario,
                task_id=str(task_id), implementation_paths=implementation_paths, environment=env,
                implementation_snapshot=implementation_before, expected_materialization=expected_materialization,
                change=change, semantic_document=json.loads((webui_path.parent / "semantic.webui.json").read_text(encoding="utf-8-sig")),
                source_message_ids=source_message_ids,
                snapshot_reader=lambda: _implementation_snapshot(implementation_roots), command_runner=self.command_runner,
                generic_report=report)
            if not application_journey["ok"]:
                passed = False
                report["passed"] = False
                report["failure"] = "application_journey_failed"
        atomic_write_json(report_path, report)
        for item in evidence:
            if item['name'] == 'report.json':
                item.update(sha256=_file_digest(report_path), bytes=report_path.stat().st_size)
        receipt = {
            "schema": BROWSER_FEEDBACK_SCHEMA,
            "ok": passed,
            "status": "passed" if passed else "failed",
            "attempt": attempt,
            "task_id": str(task_id or "").strip() or None,
            "scenario_id": scenario,
            "webspace_id": webspace,
            "space_kind": normalized_space_kind,
            "capture_only": capture_only,
            "runtime_url": control_url,
            "source": {
                "path": webui_path.resolve().as_posix(),
                "digest": source_digest,
                "semantic_digest": semantic_digest,
                "unchanged_during_observation": source_unchanged,
                "expected_materialization": expected_materialization,
                "context_packet_digest": str(context_packet_digest or "").strip() or None,
            },
            "runtime_contract": {
                "client_revision": _git_revision(client_path),
                "client_revision_basis": "declared observer source; loaded assets recorded separately",
                "client_url": str(self.client_url),
                "performance_profile": self.performance_profile,
                "webui_abi_digest": _file_digest(abi_path),
                "capability_catalog_digest": _file_digest(catalog_path),
            },
            "report": report,
            "report_digest": _file_digest(report_path),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "evidence": evidence,
            "created_at": _now_iso(),
            'verifier': {'before': verifier_before, 'after': verifier_after,
                         'unchanged_during_observation': bool(verifier_unchanged)},
            'failure_class': None if passed else 'verifier_failure' if not verifier_unchanged else
                             'environment_or_postcondition; inspect_retained_report',
        }
        if application_journey is not None:
            receipt["application_journey"] = application_journey
            receipt["evidence"].append({"name": "application-journey-receipt.json",
                "path": application_journey.get("receipt_path"), "sha256": application_journey.get("receipt_digest"),
                "visibility": "local_qualification", "media_type": "application/json"})
        if form_contract:
            receipt["form_contract"] = {
                "id": form_contract["contract_id"],
                "digest": form_contract["digest"],
                "required_browser_refs": sorted(planned),
                "static_only_refs": sorted(form["ref"] for form in form_contract["forms"] if not form["browser"]),
                "boundary": "controlled_skill_response",
            }
        from .traceability import project_change, make_behavioral_receipt, attach_behavioral_execution
        state_pinned = bool(samples) and all(sample.get('state_snapshots') and
            all(checkpoint.get('snapshot') is not None for checkpoint in sample['state_snapshots']) for sample in samples)
        context = {
            'implementation': implementation_before if all(implementation_before.values()) else None,
            'runtime': {'materialization': expected_materialization, **receipt['runtime_contract'],
                        'loaded': [sample['runtime_identity'] for sample in samples],
                        'client_assets': [sample['client_assets'] for sample in samples]}
                if expected_materialization and samples and all(sample.get('runtime_identity') and sample.get('client_assets')
                    and all(asset.get('digest') and not asset.get('error') for asset in sample['client_assets'])
                    for sample in samples) else None,
            'state': [sample['state_snapshots'] for sample in samples] if state_pinned else None,
            'environment': {'verifier': verifier_before, 'samples':[
                            {'layout': sample.get('layout'), 'viewport': sample.get('viewport'),
                             **sample['environment']} for sample in samples]}
                if samples and all(sample.get('environment') for sample in samples) else None,
        }
        graph = project_change(project_ref='scenario:' + scenario, generation=attempt,
            change={'acceptance_constraints': verification_specs}, behavioral_context=context)['graph']
        missing_axes = [key for key, value in context.items() if value is None]
        receipt['behavioral_traceability'] = {'graph': graph, 'qualification': 'incomplete' if missing_axes else 'observed',
            'missing_axes': missing_axes, 'scope': 'Generic browser gate; application journey acceptance is not implied'}
        if not missing_axes:
            verdicts = {'browser.source_unchanged': source_unchanged,
                'browser.materialization_exact': materialization_exact,
                'browser.data_authority': authoritative_data_settled,
                'browser.runner_checks': bool(report.get('passed')) and exit_code == 0,
                'browser.wide_compact': {sample.get('layout') for sample in samples} == {'wide','compact'}}
            if form_journeys_passed is not None:
                verdicts['browser.accepted_dialog_forms'] = form_journeys_passed
            observed = make_behavioral_receipt(graph, verification_refs=list(verdicts),
                execution_ref='browser:' + str(task_id) + ':' + str(attempt), observations={
                    ref: {'passed': bool(value), 'evidence_ref': 'artifact:browser/' + receipt['report_digest']} for ref, value in verdicts.items()})
            receipt['behavioral_traceability'].update(receipt=observed, graph=attach_behavioral_execution(graph, observed))
        receipt_path = output / "receipt.json"
        if not passed:
            from .browser_failure_analysis import analyze_browser_receipt
            try:
                analysis = analyze_browser_receipt(receipt, evidence_ref=receipt_path.resolve().as_posix())
            except ValueError as exc:
                receipt['fault_attribution'] = {'classification':'insufficient_evidence',
                    'next_action':'inspect_evidence','confidence':'unknown',
                    'reason':str(exc),'source_rewrite_authorized':False}
            else:
                analysis_path = output / 'failure-analysis.json'
                atomic_write_json(analysis_path, analysis)
                receipt['fault_attribution'] = {key:analysis[key] for key in
                    ('classification','next_action','confidence','source_rewrite_authorized')}
                receipt['fault_attribution']['analysis_ref'] = analysis_path.resolve().as_posix()
                receipt['evidence'].append({'name':analysis_path.name,'path':analysis_path.resolve().as_posix(),
                    'sha256':_file_digest(analysis_path),'media_type':'application/json',
                    'visibility':'local_qualification'})
        atomic_write_json(receipt_path, receipt)
        receipt["receipt_path"] = receipt_path.resolve().as_posix()
        receipt["receipt_digest"] = _file_digest(receipt_path)
        return receipt


def browser_feedback_failures(receipt: Mapping[str, Any]) -> list[str]:
    report = receipt.get("report") if isinstance(receipt.get("report"), Mapping) else {}
    failures: list[str] = []
    journey = receipt.get("application_journey") or {}
    for failure in journey.get("failures") or []:
        failures.append(f"Application journey {failure.get('layout', '')} / {failure.get('active', '')}: {failure.get('failure')}")
    for sample in report.get("samples") or []:
        if not isinstance(sample, Mapping):
            continue
        layout = str(sample.get("layout") or "viewport")
        for value in sample.get("hard_failures") or []:
            text = str(value or "").strip()
            if text:
                failures.append(f"{layout}: {text}")
    fallback = str(report.get("failure") or "").strip()
    if fallback:
        failures.append(fallback)
    return list(dict.fromkeys(failures))[:24]


__all__ = [
    "BROWSER_FEEDBACK_SCHEMA",
    "BuilderBrowserFeedbackService",
    "browser_feedback_failures",
    "browser_feedback_unavailable_reason",
]
