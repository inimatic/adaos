"""Measure the reviewed activity profile without executing a model or owner.

The comparison with the legacy Brief removes only the opt-in activity
declaration; it is a context/capacity ablation, not an equivalent experience.
The generated WebUI and locale dictionaries are reported separately. Bytes
are measured from canonical UTF-8 JSON, never treated as billed tokens.
"""
from __future__ import annotations

import argparse
import copy
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from adaos.e2e.activity_experience_conformance import activity_reference  # noqa: E402
from adaos.sdk.builder import prototype  # noqa: E402
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate  # noqa: E402
from adaos.services.builder_context import canonical, digest  # noqa: E402
from adaos.services.builder_intent import capture_intent, compile_prototype_brief  # noqa: E402
from adaos.services.ui_widget_inputs import flatten_widgets  # noqa: E402


def size(value):
    return len(canonical(value).encode("utf-8"))


def profile(brief):
    context = prototype.model_context(brief, compact=True)
    schema = prototype.semantic_provider_contract(version="v2", brief=brief)
    return {
        "compact_context_bytes": size(context),
        "provider_schema_bytes": size(schema),
        # Strict transports omit some bounds, which remain enforced by Core
        # and travel in the selected authoring guidance.
        "core_surface_capacity": 24 if brief["interface_context"]["layout"].get("activity") else 8,
        "wire_surface_capacity_keyword": schema["properties"]["capability_surfaces"].get("maxItems"),
        "context_digest": digest(context),
        "schema_digest": digest(schema),
    }


def measure(name, repetitions):
    candidate, brief = activity_reference(ROOT, name)
    design = copy.deepcopy(brief["interface_context"])
    del design["layout"]["activity"]
    prior = compile_prototype_brief(capture_intent(brief["problem"]["value"]), interface_context=design)
    rows, durations = [], []
    for _ in range(repetitions):
        start = time.perf_counter()
        rows.append(compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=f"fixture:activity-{name}"))
        durations.append(round(time.perf_counter() - start, 6))
    result = rows[0]
    if any(row["semantic_document"] != result["semantic_document"] or row["webui"] != result["webui"]
           for row in rows):
        raise RuntimeError("The activity realization is not deterministic")
    page = result["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    widgets = flatten_widgets(page["widgets"])
    activity = candidate["layout"]["activity"]
    prefix = "activity-" + activity["id"] + "-"
    # Count only the new presentation wrappers and navigation itself. Their
    # existing child realizations are represented by refs rather than counted
    # twice; runtime metadata is not part of the semantic source.
    wrappers = []
    for row in widgets:
        if row["id"].startswith(prefix):
            item = {key: value for key, value in row.items() if key != "children"}
            if "children" in row:
                item["child_refs"] = [child["id"] for child in row["children"]]
            wrappers.append(item)
    return {
        "reference": name,
        "activity_kind": activity["kind"],
        "surface_count": len(candidate["capability_surfaces"]),
        "moment_count": len(activity["moments"]),
        "activity_declaration_bytes": size(activity),
        "activity_wrapper_count": len(wrappers),
        "activity_wrapper_metadata_bytes": size(wrappers),
        "candidate_bytes": size(candidate),
        "semantic_document_bytes": size(result["semantic_document"]),
        "webui_bytes": size(result["webui"]),
        "locale_dictionary_bytes": size(result["locale_dictionaries"]),
        "rendered_widget_count": len(widgets),
        "legacy_context_without_activity": profile(prior),
        "activity_context": profile(brief),
        "compiler_seconds": durations,
        "compiler_median_seconds": statistics.median(durations),
        "deterministic": True,
        "semantic_digest": result["semantic_digest"],
        "webui_digest": digest(result["webui"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repetitions", type=int, choices=range(1, 11), default=3)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("Use a new evidence file; preserve the earlier measurement")
    result = {
        "schema": "adaos.e2e.activity_experience_measurement.v1",
        "scope": "model-free, exact reviewed reference; legacy context removes activity only, not equivalent UX",
        "model_calls": 0,
        "provider_usage": None,
        "rows": [measure(name, args.repetitions) for name in ("builder", "pm")],
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
