"""Export the Core-owned tool declarations used by the hosted Root reader."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from adaos.services.root_mcp.hosted_application_registry import hosted_registry_contracts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path, help="AdaOS backend repository checkout")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = args.backend / "backend" / "hostedApplicationRegistryContracts.ts"
    payload = json.dumps(hosted_registry_contracts(), ensure_ascii=False, indent=2)
    expected = (
        "// Generated from Core RootMcpToolContract declarations.\n"
        f"export const hostedApplicationRegistryTools = {payload}\n"
    )
    if args.check:
        if target.read_text(encoding="utf-8") != expected:
            parser.exit(1, f"Hosted registry declarations differ from Core at {target}\n")
    else:
        target.write_text(expected, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
