"""Generate an isolated, actual owner-journal replay for the Client test."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from adaos.e2e.composable_workspace_owner import browser_owner_observation_packet


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path, help="Managed isolated run directory")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    fixtures = Path(__file__).resolve().parents[1] / "tests/fixtures/composable_workspaces"
    packet = browser_owner_observation_packet(fixtures, args.work_dir)
    args.output.write_text(json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8")
    for name, row in packet["references"].items():
        print(name, row["source_snapshot_digest"], row["receipt"]["digest"], row["task_id"])


if __name__ == "__main__":
    main()
