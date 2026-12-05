"""Read the publisher's retained, verified whole-project source for an accepted release."""
from adaos.services.artifact_pipeline.candidates import CandidateStore


def retained_edition(store, app, digest):
    release = store.get_release(app.application_id, digest)
    source = release.project_release
    if (source.release_digest != digest or source.project_id != app.legacy_project_id
            or release.publisher_ref != app.publisher_ref):
        raise ValueError("Retained edition belongs to another Application or release")
    candidates = CandidateStore(store.state_dir / "artifact_pipeline" / "candidates")
    try:
        candidate = candidates.load(release.accepted_candidate_id) if release.accepted_candidate_id else None
    except FileNotFoundError:
        candidate = None
    if candidate and (candidate.project_id != source.project_id or candidate.release_digest != digest
                      or candidate.source_ref != source.source_ref or candidate.status != "accepted"):
        raise ValueError("Accepted Candidate and retained release disagree. Refresh the edition evidence")
    return release, candidate


def confirmed_edition(store, app, digest, sync):
    from adaos.services.applications.test_acceptance import confirmed_source_change

    record, candidate = retained_edition(store, app, digest)
    source = record.project_release
    receipts = [v["source_custody"] for v in source.validation_evidence if isinstance(v.get("source_custody"), dict)]
    if not candidate or not receipts or any(receipt != receipts[0] for receipt in receipts):
        raise ValueError("Restore the accepted Candidate and its confirmed whole-Project source receipt")
    custody = receipts[0]
    change = confirmed_source_change(sync, candidate, source, custody)
    confirmed, snapshot = sync.read_confirmed_snapshot(source.project_id, change, operation_id=custody["operation_id"])
    if any(confirmed.get(k) != custody.get(k) for k in ("commit", "repository", "tree", "snapshot_digest", "retention_ref", "operation_id")):
        raise ValueError("The live source proof differs from the accepted edition")
    return source, candidate, snapshot
