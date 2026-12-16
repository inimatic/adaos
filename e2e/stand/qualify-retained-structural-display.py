"""Re-admit a retained workspace with one untitled group and typed source authority.

The first-stage adaptation is local and explicit. The actual second-stage
response is used without changes. This never starts a runtime or a model job.
"""
from __future__ import annotations

import argparse
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from jsonschema import Draft202012Validator

from adaos.e2e.activity_design_conformance import require, retained_compiler_payload
from adaos.services.builder.activity_design_proposal import PROFILE_V5
from adaos.services.builder.interpretation_delivery import decode_proposal, request_packet
from adaos.services.builder.semantic_graph import digest
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype_candidate,
    semantic_prototype_provider_contract,
)
from adaos.services.builder.task_interpretation import TaskInterpretationRejected, admit_interpretation
from adaos.services.builder.task_spec import seal
from adaos.services.ui_component_contracts import project_workspace_component_contract


def _one(items, key, value):
    rows = [item for item in items if item.get(key) == value]
    require(len(rows) == 1, f"Expected exactly one {key}={value}")
    return rows[0]


def _widgets(value, id_):
    if isinstance(value, dict):
        if value.get("id") == id_:
            yield value
        for item in value.values():
            yield from _widgets(item, id_)
    elif isinstance(value, list):
        for item in value:
            yield from _widgets(item, id_)


def _without(row, *keys):
    return {key: value for key, value in row.items() if key not in keys}


def qualify(case: Path, group_id: str) -> dict:
    [journal] = (case / "generation").glob("builder-interpretation-*.json")
    filenames = (
        "prepared.json", "reviewed-intent.json", "actual-candidate.json",
        "generation-job.json", "compiled.json", journal.relative_to(case).as_posix(),
    )
    snapshots = {name: (case / name).read_bytes() for name in filenames}
    prepared, intent, raw, job, historic, frozen = (json.loads(snapshots[name]) for name in filenames)
    old_brief = prepared["prototype_brief"]
    original = json.loads(frozen["result"]["output_text"])
    old_task = frozen["task_spec"]
    old_wire = frozen["options"]["text"]["format"]
    require(frozen["status"] == "succeeded" and old_wire["strict"], "No retained strict first-stage success")
    Draft202012Validator(old_wire["schema"]).validate(original)
    _, reopened = admit_interpretation(old_task, decode_proposal(frozen), intent)
    require(reopened == old_brief, "First-stage replay must produce the exact retained Brief")
    require(job["status"] == "succeeded" and json.loads(job["output_text"]) == raw,
            "The second-stage candidate is not the exact retained provider result")
    Draft202012Validator(prepared["provider_output_schema"]).validate(raw)
    scope = old_task["scope"]["project_ref"].partition(":")[2]
    require(bool(scope), "The retained Project is not bound")
    def compile_candidate(brief):
        return compile_semantic_prototype_candidate(raw, brief=brief, project_ref=f"project:{scope}")

    before = compile_candidate(old_brief)
    compatibility = retained_compiler_payload(historic, before)

    task = seal({**old_task, "activity_design_profile": PROFILE_V5})
    packet = request_packet(task, output_mode="typed_display_authority")
    validator = Draft202012Validator(packet["wire_schema"])
    local = deepcopy(original)
    design = local["activity_design"]
    group = _one(design["groups"], "id", group_id)
    require(group["layout"] in {"stack", "row", "grid"} and group.get("title"),
            "The probe needs a previously titled structural group")
    group["title"] = None
    for moment in design["activity"]["moments"]:
        require("advice" not in moment, "Use a retained pre-advice profile")
        moment["advice"] = None
    validator.validate(local)

    def decode(payload):
        return decode_proposal({
            "options": {"text": {"format": {"name": packet["wire_name"]}}},
            "task_spec": task, "result": {"output_text": json.dumps(payload, ensure_ascii=False)},
        })

    # A proposed display label may be copy; it cannot bind this task by fiat.
    unowned = deepcopy(local)
    unowned["constraints"].append({
        "kind": "field_label", "clause_ids": local["constraints"][0]["clause_ids"],
        "subject": "status", "values": ["Probe-only caption"],
    })
    bad_index = len(local["constraints"])
    require([list(error.absolute_path) for error in validator.iter_errors(unowned)] == [["constraints", bad_index]],
            "The opt-in wire must reject an exact caption lacking a source directive")
    try:
        admit_interpretation(task, decode(unowned), intent)
    except TaskInterpretationRejected as error:
        require(any(item["gate"] == "G3" and item["code"] == "task.constraint_authority_unproved"
                    and item["path"] == f"$.constraints[{bad_index}]" for item in error.findings),
                "Local source admission did not independently refuse the caption")
    else:
        raise ValueError("An unowned exact caption acquired local authority")

    _, new_brief = admit_interpretation(task, decode(local), intent)
    require(_without(old_brief, "brief_id", "digest", "interface_context", "task_contract")
            == _without(new_brief, "brief_id", "digest", "interface_context", "task_contract"),
            "A reversible group heading must not change the business Brief")
    require(_without(old_brief["task_contract"], "proposal_digest")
            == _without(new_brief["task_contract"], "proposal_digest"),
            "Literal source, constraints, requirements, data or transitions changed")
    Draft202012Validator(semantic_prototype_provider_contract(version="v2", brief=new_brief)).validate(raw)
    after = compile_candidate(new_brief)
    stable = (
        "schema", "prototype_resources", "representative_state_checks", "source_map",
        "requirement_runtime_map", "binding_expansions", "component_contract",
        "capability_gaps", "automation_requirements", "process_constraints", "validation",
        "representative_surface_checks",
    )
    require(all(before[key] == after[key] for key in stable), "A stable compiler witness changed")
    require(_without(before["task_acceptance"], "candidate_digest", "contract_digest")
            == _without(after["task_acceptance"], "candidate_digest", "contract_digest"),
            "The acceptance findings, literal coverage or runtime checks changed")
    document = deepcopy(before["semantic_document"])
    _one(document["layout"]["workspace"]["groups"], "id", group_id)["title"] = None
    for moment in document["layout"]["activity"]["moments"]:
        require("advice" not in moment, "Use a retained pre-advice semantic document")
        moment["advice"] = None
    require(_without(document, "brief_ref", "brief_digest")
            == _without(after["semantic_document"], "brief_ref", "brief_digest"),
            "The semantic document differs beyond the target heading, versioned null advice and Brief identity")

    expected_ui = deepcopy(before["webui"])
    [widget] = _widgets(expected_ui, "workspace-group-" + group_id)
    copy_key = widget.pop("title_i18n")["key"]
    widget.pop("title")
    authored_provenance = expected_ui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]
    authored_provenance.update({
        "brief_ref": new_brief["brief_id"], "semantic_digest": after["semantic_digest"],
        "workspace_component_contract": project_workspace_component_contract("1.10.0")["provenance"],
    })
    expected_locales = deepcopy(before["locale_dictionaries"])
    for dictionary in expected_locales.values():
        dictionary.pop(copy_key)
    require(after["webui"] == expected_ui and after["locale_dictionaries"] == expected_locales,
            "Authored WebUI must change only the target heading, locale key and derived provenance")
    require(all((case / name).read_bytes() == data for name, data in snapshots.items()), "Retained evidence changed")
    return {
        "schema": "adaos.e2e.retained_structural_display.v1",
        "mode": "local_diagnostic_replay_not_fresh_model_output",
        "provider_calls": 0, "runtime_calls": 0, "published": False,
        "recorded_source_sha256": {name: sha256(value).hexdigest() for name, value in snapshots.items()},
        "source_digest": task["source"]["digest"], "first_stage_wire": packet["wire_name"],
        "adapted_first_stage_digest": digest(local), "local_adaptations": [
            "opt_in_task_profile", "one_structural_group_title_null", "explicit_absence_of_moment_advice",
        ],
        "declined_unowned_caption": {"wire": True, "local_g3": True},
        "unchanged_second_stage_candidate": True,
        "before": {"brief_ref": old_brief["brief_id"], "semantic_digest": before["semantic_digest"]},
        "after": {"brief_ref": new_brief["brief_id"], "semantic_digest": after["semantic_digest"]},
        "exact_retained_replay": compatibility, "compiler_payload_invariants": list(stable),
        "group": {"id": group_id, "children": [child["id"] for child in widget["children"]],
                  "removed_copy_key": copy_key, "locales": sorted(expected_locales)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, required=True, help="directory of a retained native workspace case")
    parser.add_argument("--group", required=True, help="exact existing structural group ID")
    parser.add_argument("--out", type=Path, required=True, help="new report file under e2e/artifacts")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    artifacts = (root / "e2e" / "artifacts").resolve()
    case = args.case.resolve()
    out = args.out.resolve()
    if not out.is_relative_to(artifacts) or out.is_relative_to(case) or out.exists():
        parser.error("Use a new report path under e2e/artifacts, separate from the retained input")
    receipt = qualify(case, args.group)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    print(out)


if __name__ == "__main__":
    main()
