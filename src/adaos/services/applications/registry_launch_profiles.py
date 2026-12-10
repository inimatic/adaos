"""Bounded, non-authorizing browser launch qualification from APREG edges."""
from __future__ import annotations

import sqlite3
from typing import Any, Mapping


LAUNCH_PROFILE_SCHEMA = "adaos.invocation.launch_profile.v1"


def launch_profile(
    con: sqlite3.Connection, webspace_id: str, scenario_id: str,
    identity: Mapping[str, Any], surfaces: list[dict[str, str]],
) -> dict[str, Any] | None:
    """Discover the actual selected declarations for this render cut.

    This is a small qualification hint, not an admission receipt. Issuance
    still verifies the exact owner, current materialization, and package
    launcher. No source file or grant is opened for this observation.
    """
    page = None
    app_id = identity.get("application_id")
    release_digest = identity.get("application_release_digest")
    if app_id and release_digest and con.execute(
        """SELECT 1 FROM application_selected_entrypoint_index e
           JOIN application_selected_placement_index p ON p.application_id=e.application_id
           JOIN application_selected_release_index s ON s.application_id=e.application_id
             AND s.entrypoint_status='exact'
           WHERE e.application_id=? AND e.release_digest=? AND e.presentation_ref=? AND p.webspace_id=?""",
        (app_id, release_digest, f"scenario:{scenario_id}", webspace_id),
    ).fetchone():
        page = {"application_id": app_id, "release_digest": release_digest}
    pairs = sorted({(item["presentation_ref"], item["component_ref"]) for item in surfaces})
    if len(pairs) > 512:
        return None
    matches: dict[tuple[str, str], list[tuple[str, str]]] = {}
    if pairs:
        placeholders = ",".join("(?,?)" for _ in pairs)
        arguments = [value for pair in pairs for value in pair] + [webspace_id]
        for row in con.execute(
            f"""WITH requested(ref,component) AS (VALUES {placeholders})
                SELECT r.ref,r.component,e.application_id,e.release_digest
                FROM requested r
                JOIN application_selected_entrypoint_index e ON e.presentation_ref=r.ref
                JOIN application_selected_placement_index p ON p.application_id=e.application_id
                JOIN application_selected_release_index s ON s.application_id=e.application_id
                  AND s.entrypoint_status='exact'
                JOIN application_active_delivery_index d ON d.application_id=e.application_id
                  AND d.component_ref=r.component AND d.source='selected' AND d.relation='component'
                WHERE p.webspace_id=?
                ORDER BY r.ref,r.component,e.application_id""",
            arguments,
        ):
            matches.setdefault((row[0], row[1]), []).append((row[2], row[3]))
    modals = []
    for item in surfaces:
        owners = matches.get((item["presentation_ref"], item["component_ref"]), [])
        if not owners:
            continue
        # Ambiguity is not silently converted to legacy. The issuer will
        # report the typed failure for this actual rendered launcher.
        modals.append({
            "modal_id": item["modal_id"], "launcher_id": item["launcher_id"],
            "presentation_ref": item["presentation_ref"],
            **({"application_id": owners[0][0], "release_digest": owners[0][1]}
               if len(owners) == 1 else {"ambiguous": True}),
        })
    if page is None and not modals:
        return None
    return {"schema": LAUNCH_PROFILE_SCHEMA, "page": page, "modals": modals}
