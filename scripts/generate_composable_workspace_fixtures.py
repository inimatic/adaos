"""Materialize the two model-free semantic reference witnesses for Client tests."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from adaos.services.builder.semantic_prototype import (  # noqa: E402
    compile_semantic_prototype, compile_semantic_prototype_candidate, semantic_prototype_provider_contract,
)

SOURCE = ROOT / "tests/fixtures/composable_workspaces"
CLIENT = ROOT / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces"


def encoded(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def compact_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def compile_reference(name, *, preview=False):
    candidate = json.loads((SOURCE / f"{name}.candidate.json").read_text(encoding="utf-8"))
    brief = json.loads((SOURCE / f"{name}.brief.json").read_text(encoding="utf-8"))
    if preview:
        from adaos.e2e.composable_workspace_conformance import workspace_preview_reference
        candidate, brief = workspace_preview_reference(candidate, brief, name)
        name += ".preview"
    result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=f"fixture:cw-{name}")
    canonical = result["semantic_document"]
    repeated = compile_semantic_prototype(canonical, brief=brief, project_ref=f"fixture:cw-{name}")
    if repeated["webui"] != result["webui"] or repeated["source_map"] != result["source_map"]:
        raise RuntimeError("Canonical source recompilation changed the reference realization")
    provider = semantic_prototype_provider_contract(version="v2", brief=brief)
    return result, {
        "reference": name, "candidate_bytes": compact_size(candidate), "canonical_source_bytes": compact_size(canonical),
        "compiled_webui_bytes": compact_size(result["webui"]), "provider_schema_bytes": compact_size(provider),
        "semantic_digest": result["semantic_digest"], "fixture_surface_checks": len(result["representative_surface_checks"]),
        "model_calls": 0, "owner_effects": 0, "scope": "model-free fixture-only compiler witness",
    }


def main() -> int:
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    measurements = []
    for reference, preview in (("builder", False), ("pm", False), ("builder", True), ("pm", True)):
        result, measurement = compile_reference(reference, preview=preview)
        name = measurement["reference"]
        measurements.append(measurement)
        locales = result["locale_dictionaries"]
        if not locales.get("ru") or any(re.search(r"\?{3,}", text) for text in locales["ru"].values()):
            raise RuntimeError("Corrupt reference localization; do not qualify placeholder text as Russian")
        outputs = {SOURCE / f"{name}.semantic.webui.json": result["semantic_document"],
                   CLIENT / f"{name}.compiled.webui.json": result["webui"],
                   CLIENT / f"{name}.compiled.locales.json": locales}
        for path, value in outputs.items():
            text = encoded(value)
            if args.check:
                if not path.is_file() or path.read_text(encoding="utf-8") != text:
                    raise SystemExit(f"Stale composable workspace reference: {path}")
            else:
                path.write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps(measurements, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
