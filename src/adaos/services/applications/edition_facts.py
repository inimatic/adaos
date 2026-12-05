"""Versioned publisher facts. Labels, grouping and interaction belong to the consumer."""
from __future__ import annotations

from adaos.domain.artifact_release import canonical_payload_digest


def edition_facts(application_id, webspace_id, positions, runtime, *, basis=None,
                  history_offset=0, history_limit=20, expected_revision=None):
    if type(history_offset) is not int or history_offset < 0 or type(history_limit) is not int or not 1 <= history_limit <= 50:
        raise ValueError("Choose a nonnegative history offset and a limit between 1 and 50")
    if history_offset and not expected_revision:
        raise ValueError("Supply the edition revision to read another history page")
    stable = None
    if positions.get("digest"):
        stable = {"version": positions["stable"], "release_digest": positions["digest"],
                  "parent": positions.get("parent"), **(positions.get("stable_source") or {})}
    tracks = {name: {"draft_count": (positions["tracks"].get(name) or {}).get("draft_count", 0), "private_beta": None}
              for name in ("development", "maintenance")}
    history = []
    for beta in positions.get("private_betas", ()):
        track = beta.get("track")
        if track not in tracks:
            reason = "track_unrecorded"
        elif track == "maintenance" and (not stable or beta.get("base_release_digest") != stable["release_digest"]):
            reason = "previous_stable_basis"
        elif tracks[track]["private_beta"]:
            reason = "superseded"
        else:
            tracks[track]["private_beta"] = beta
            continue
        history.append({**beta, "reason": reason})
    selected = None
    if runtime.get("release_digest"):
        selected = {k: runtime.get(k) for k in ("release_digest", "version", "candidate_id", "source", "admission_kind")}
    facts = {"schema": "adaos.applications.edition_facts.v1", "application_id": application_id,
             "webspace_id": webspace_id, "development": {"version": positions.get("alpha"), "basis": basis},
             "channels": {"stable": stable, "beta": positions.get("public_beta")}, "tracks": tracks, "selected": selected}
    revision = canonical_payload_digest({"facts": facts, "history": history})
    if expected_revision and revision != expected_revision:
        raise ValueError("Edition facts changed. Read the first page again")
    end = history_offset + history_limit
    return {**facts, "revision": revision, "history": history[history_offset:end],
            "history_total": len(history), "next_offset": end if end < len(history) else None}
