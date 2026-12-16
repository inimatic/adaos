"""Pin the actual installed/selected Application, independently of old workflow history."""
from pathlib import Path

from adaos.domain.application import RuntimeSelection
from adaos.services.applications.runtime_channel import RuntimeChannelSnapshot, RuntimeChannelConflict
from adaos.services.applications.runtime import get_application_service
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.builder.traceability import digest


def capture(state_dir, project_id, *, include_development_basis=True):
    store = get_application_service(Path(state_dir)).store
    applications = store.list_source_applications("project", project_id)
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
        cut = store.read_application_runtime_channel(app.application_id)
        payload["selections"] = [row.to_dict() for row in sorted(cut.placements, key=lambda item: item.webspace_id)]
        payload["runtime_channel_cut"] = cut.review_payload()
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
    channel_fields = {"selections", "runtime_channel_cut"}
    if {k: v for k, v in before.items() if k not in channel_fields} != {
            k: v for k, v in after.items() if k not in channel_fields}:
        return None
    installed = (before.get("installation") or {}).get("release_digest")
    if not installed or len(before["selections"]) != len(after["selections"]):
        return None
    try:
        source = _channel_basis(before)
        target = _channel_basis(after)
    except (ValueError, KeyError, RuntimeChannelConflict):
        return None
    left_edition, right_edition = source.selected_edition, target.selected_edition
    if (left_edition is None or right_edition is None
            or (left_edition.source, left_edition.runtime_root_ref, left_edition.release_digest) != (
                "local_trial", "trial:" + candidate, ref["release_digest"])
            or (right_edition.source, right_edition.runtime_root_ref, right_edition.release_digest) != (
                "stable_installation", "workspace", installed)):
        return None
    if "runtime_channel_cut" in before:
        if (target.edition_revision != source.edition_revision + 1
                or target.placements_revision != source.placements_revision + bool(source.placements)):
            return None
    elif not source.placements:
        # A pre-header basis could not review a logical unplaced source.
        return None
    for left, right in zip(before["selections"], after["selections"], strict=True):
        expected = {**left, "source": "stable_installation", "runtime_root_ref": "workspace",
                    "release_digest": installed, "revision": left["revision"] + 1, "updated_at": right["updated_at"]}
        if right != expected:
            return None
    return {"ref": observed["ref"], "digest": observed["digest"]}


def _channel_basis(payload):
    placements = tuple(RuntimeSelection.from_mapping(item) for item in payload["selections"])
    review = payload.get("runtime_channel_cut")
    return (RuntimeChannelSnapshot.from_review(payload["application_id"], placements, review)
            if review is not None else RuntimeChannelSnapshot.from_legacy(payload["application_id"], placements))


def require_current(state_dir, reference):
    payload = _read_pinned(state_dir, reference)
    current = capture(state_dir, payload["project_id"], include_development_basis="development_source_basis" in payload)
    if current["basis"] != payload:
        # Retain an exact pre-header review only at its unchanged migration
        # cut. A new native history, retired or unplaced selected edition
        # requires a fresh basis rather than pretending empty lists match.
        if ("runtime_channel_cut" not in payload and "runtime_channel_cut" in current["basis"]
                and {k: v for k, v in current["basis"].items() if k != "runtime_channel_cut"} == payload):
            old, observed = _channel_basis(payload), _channel_basis(current["basis"])
            if (observed.edition_revision <= 1 and observed.placements_revision <= 1
                    and observed.matches_review(old.placements, None)):
                return {"ref": reference, "digest": digest(payload), "basis": payload}
        raise ValueError("Application implementation basis changed; rebase the Change before Trial preparation")
    return current


def references(change):
    return [ref for run in change.get("runs", []) if run.get("activity") == "plan_change_set"
            for ref in run.get("input_refs", []) if str(ref).startswith("implementation_basis:")]


def require_change_basis(state_dir, change):
    for reference in references(change):
        require_current(state_dir, reference)
