"""Compare a published conversational package with the scoped Hub authoring catalog."""

import argparse
import json
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from adaos.apps.cli.active_control import resolve_control_token
from adaos.services.conversational_artifacts import is_catalog_vocabulary
from adaos.services.conversational_pipeline import compile_conversational_package


def compare(package, descriptor, inventory):
    source_digest = package.package_digest
    expected_intents = {row["id"]: row for row in package.input_source["intents"]}
    affordances = {row["id"]: row for row in package.affordances_source["affordances"]}
    expected_commands = {}
    for key, value in expected_intents.items():
        invokable = value["kind"] in {"workflow_command", "query", "skill_invocation"}
        affordance = affordances.get(value.get("affordance_id"), {}) if invokable else {}
        expected_commands[key] = {
            "kind": value["kind"],
            "workflow": (value.get("workflow") or affordance.get("workflow")) if invokable else None,
            "skill_invocation": (value.get("skill_invocation") or affordance.get("skill_invocation")) if invokable else None,
            "slots": value["slots"],
            "action_policy": affordance.get("action_policy"),
            "required_capabilities": affordance.get("required_capabilities", []),
        }
    catalog = descriptor.get("conversational_package") or {}
    commands = catalog.get("commands") or {}
    exact_commands = {
        key for key, expected in expected_commands.items()
        if key in commands and all(commands[key].get(k) == v for k, v in expected.items())
    }
    expected_templates = {
        r["id"]: (r["intent_id"], r["locale"], r["text"], r["entities"], r["source"])
        for r in package.examples_source["examples"] if is_catalog_vocabulary(r)
    }
    expected_matchers = {
        r["id"]: (r["intent_id"], r["locale"], r["kind"], r["pattern"], r["flags"], r["slots"], r["source"])
        for r in package.matchers_source.get("matchers", []) if is_catalog_vocabulary(r)
    }
    rows = [r for r in inventory.get("templates", []) if r["payload"].get("package_digest") == source_digest]
    example_rows = [r for r in rows if r["kind"] == "example"]
    templates = {
        p["id"]: (r["intent"], p["locale"], p["text"], p["entities"], p["vocabulary_source"])
        for r in example_rows for p in (r["payload"],)
    }
    matcher_rows = [r for r in rows if r["kind"].endswith("_matcher")]
    matchers = {
        p["id"]: (r["intent"], p["locale"], r["kind"].removesuffix("_matcher"), p["pattern"],
                  p["flags"], p["slots"], p["vocabulary_source"])
        for r in matcher_rows for p in (r["payload"],)
    }
    command_rows = [r for r in rows if r["kind"] == "command_descriptor"]
    owner_ref = package.manifest["owner_ref"]
    owner = {"type": owner_ref["kind"], "id": owner_ref["id"]}
    checks = {
        "owner_catalog": descriptor.get("ok") is True and descriptor.get("owner") == owner and catalog.get("status") == "valid",
        "package_digest": catalog.get("source_digest") == source_digest,
        "workflow_digest": catalog.get("workflow_digest") == (
            package.workflow_artifact.definition_digest if package.workflow_artifact else None),
        "commands_and_bindings": exact_commands == set(expected_intents) == set(commands),
        "command_descriptors": {r["intent"] for r in command_rows} == set(expected_intents)
                               and len(command_rows) == len(expected_intents)
                               and all(all(r["payload"].get(k) == v for k, v in expected_commands[r["intent"]].items())
                                       for r in command_rows),
        "templates": inventory.get("ok") is True and expected_templates == templates and len(example_rows) == len(templates),
        "matchers": matchers == expected_matchers and len(matcher_rows) == len(matchers),
        "read_only": bool(rows) and all(r["mutation"] == "none" and r["owner"] == owner for r in rows),
    }
    return {
        "ok": all(checks.values()), "checks": checks, "source_digest": source_digest,
        "declared_commands": sorted(expected_intents), "matched_commands": sorted(exact_commands),
        "examples": {"expected": len(expected_templates), "observed": len(templates)},
        "matchers": {"expected": len(expected_matchers), "observed": len(matchers)},
        "vocabulary_conflicts": catalog.get("vocabulary_conflicts"),
    }


def qualify(component, api_url, webspace):
    manifest = "skill.yaml" if (component / "skill.yaml").is_file() else "scenario.yaml"
    compiled = compile_conversational_package(component, manifest_name=manifest, build_static_report=False)
    if not compiled.valid:
        return {"ok": False, "package_errors": [r["code"] for r in compiled.validation.report["diagnostics"]]}
    package = compiled.package
    owner = package.manifest["owner_ref"]
    with requests.Session() as client:
        client.trust_env = False
        client.headers["X-AdaOS-Token"] = resolve_control_token(base_url=api_url)
        prefix = f"{api_url.rstrip('/')}/api/nlu/teacher/{quote(webspace, safe='')}"

        def read(path, params=None):
            res = client.get(prefix + path, params=params, timeout=30, allow_redirects=False)
            if res.status_code != 200:
                raise ValueError(f"Hub returned HTTP {res.status_code} for {path}")
            return res.json()

        descriptor = read(f"/{owner['kind']}s/{quote(owner['id'], safe='')}/nlu")
        inventory = read("/templates", {"owner_type": owner["kind"], "owner_id": owner["id"], "include_system_actions": False})
    return compare(package, descriptor, inventory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", type=Path, required=True)
    parser.add_argument("--api", default="http://127.0.0.1:8777")
    parser.add_argument("--webspace", default="desktop")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    location = urlsplit(args.api)
    if location.scheme not in {"http", "https"} or location.hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("--api must be a loopback Hub or a local port forward to the stand")
    result = qualify(args.component, args.api, args.webspace)
    encoded = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    raise SystemExit(0 if result["ok"] else 1)
