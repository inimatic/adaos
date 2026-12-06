"""Pin the actual installed/selected Application, independently of old workflow history."""
from pathlib import Path

from adaos.services.applications.runtime import get_application_service
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.builder.traceability import digest


def capture(state_dir, project_id, *, include_development_basis=True):
    store = get_application_service(Path(state_dir)).store
    applications = [app for app in store.list_applications() if app.legacy_project_id == project_id]
    if len(applications) > 1:
        raise ValueError("Implementation basis requires an unambiguous Project Application")
    payload = {"schema": "adaos.builder.implementation_basis.v1", "project_id": project_id,
               "application_id": None, "installation": None, "channels": {}, "selections": []}
    if applications:
        app = applications[0]
        payload["application_id"] = app.application_id
        if include_development_basis:
            from adaos.services.applications.source_alignment import read_basis
            development = read_basis(state_dir, app)
            if development:
                payload["development_source_basis"] = {key: development[key] for key in
                    ("release_digest", "source_commit", "result_digest")}
        try:
            installation = store.get_installation(app.application_id)
        except FileNotFoundError:
            # A registered DEV Application can prepare its first Beta before
            # any Stable installation exists. Its channels/selections still
            # form part of the exact basis and must invalidate stale Changes.
            installation = None
        if installation:
            payload["installation"] = {"release_digest": installation.installed_release_digest,
                                       "status": installation.status, "revision": installation.revision}
        payload["channels"] = store.get_channels(app.application_id).get("channels") or {}
        payload["selections"] = sorted([row.to_dict() for row in store.list_runtime_selections()
                                         if row.application_id == app.application_id], key=lambda row: row["webspace_id"])
    identity = digest(payload)
    atomic_write_json(Path(state_dir) / "builder/implementation-bases" / f"{identity[7:]}.json", payload)
    return {"ref": "implementation_basis:" + identity[7:], "digest": identity, "basis": payload}


def _read_pinned(state_dir, reference):
    import json
    prefix, _, key = str(reference).partition(":")
    if prefix != "implementation_basis" or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Invalid implementation basis reference")
    path = Path(state_dir) / "builder/implementation-bases" / f"{key}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if digest(payload) != "sha256:" + key:
        raise ValueError("Implementation basis integrity mismatch")
    return payload


def reviewed_trial_successor(state_dir, approved_ref, subject):
    """Prove that the only change to an approved basis is this Trial's rollback to its installed release."""
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    before = _read_pinned(state_dir, approved_ref)
    candidate = subject["candidate_id"]
    activation = TrialActivationStore(Path(state_dir) / "artifact_pipeline/trial-activations").load(candidate) or {}
    ref = activation.get("candidate_ref") or {}
    if (activation.get("status") != "detached" or (activation.get("rollback") or {}).get("status") != "rolled_back"
            or ref.get("candidate_id") != candidate or ref.get("package_digest") != subject["package_digest"]
            or (activation.get("release_ref") or {}).get("project_id") != before["project_id"]):
        return None
    observed = capture(state_dir, before["project_id"])
    after = observed["basis"]
    if {k: v for k, v in before.items() if k != "selections"} != {k: v for k, v in after.items() if k != "selections"}:
        return None
    installed = (before.get("installation") or {}).get("release_digest")
    if not installed or len(before["selections"]) != len(after["selections"]):
        return None
    changed = False
    for left, right in zip(before["selections"], after["selections"], strict=True):
        if left.get("runtime_root_ref") != "trial:" + candidate:
            if left != right:
                return None
            continue
        if left.get("source") != "local_trial" or left.get("release_digest") != ref["release_digest"]:
            return None
        expected = {**left, "source": "stable_installation", "runtime_root_ref": "workspace",
                    "release_digest": installed, "revision": left["revision"] + 1, "updated_at": right["updated_at"]}
        if right != expected:
            return None
        changed = True
    return {"ref": observed["ref"], "digest": observed["digest"]} if changed else None


def require_current(state_dir, reference):
    payload = _read_pinned(state_dir, reference)
    current = capture(state_dir, payload["project_id"], include_development_basis="development_source_basis" in payload)
    if current["basis"] != payload:
        raise ValueError("Application implementation basis changed; rebase the Change before Trial preparation")
    return current


def references(change):
    return [ref for run in change.get("runs", []) if run.get("activity") == "plan_change_set"
            for ref in run.get("input_refs", []) if str(ref).startswith("implementation_basis:")]


def require_change_basis(state_dir, change):
    for reference in references(change):
        require_current(state_dir, reference)
