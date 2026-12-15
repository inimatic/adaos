"""Use the same queue and CPU worker from the operating-system owner account."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import threading

from .engine import CpuEngine
from .export import write_document
from .models import PROFILE, PROFILES, provision
from .store import Store
from .worker import work


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Данные навыка на узле")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("provision")
    add = commands.add_parser("import")
    add.add_argument("files", metavar="file", type=Path, nargs="+")
    start = commands.add_parser("enqueue")
    start.add_argument("recording")
    start.add_argument("--start-ms", type=int, default=0)
    start.add_argument("--end-ms", type=int)
    start.add_argument("--channel", choices=("mix", "left", "right"), default="mix")
    start.add_argument("--profile", choices=PROFILES, default=PROFILE)
    run = commands.add_parser("work")
    run.add_argument("--job")
    run.add_argument("--threads", type=int, choices=range(1, 17), default=2)
    show = commands.add_parser("status")
    show.add_argument("job", nargs="?")
    out = commands.add_parser("export")
    out.add_argument("job")
    out.add_argument("output", type=Path)
    args = parser.parse_args()
    store = Store(args.data)
    if args.command == "provision":
        provision(store.root / "models")
        print("CPU-модели готовы")
    elif args.command == "import":
        rows = [{key: row[key] for key in ("id", "title", "duration_ms", "channels")}
                for row in map(store.import_recording, args.files)]
        print(json.dumps(rows[0] if len(rows) == 1 else rows, ensure_ascii=False))
    elif args.command == "enqueue":
        print(store.enqueue(args.recording, args.start_ms, args.end_ms, args.channel, args.profile))
    elif args.command == "work":
        work(store, CpuEngine(store.root / "models", args.threads), threading.Event(), job_id=args.job)
        if args.job is not None:
            job = store.job(args.job)
            print(json.dumps({key: job[key] for key in ("id", "state", "stage", "processed_ms", "error")}, ensure_ascii=False))
            return 0 if job["state"] == "succeeded" else 1
    elif args.command == "status":
        rows = store.jobs()
        if args.job is not None:
            rows = [row for row in rows if row["id"] == args.job]
        print(json.dumps(rows, ensure_ascii=False))
    elif args.command == "export":
        if args.output.suffix.lower() != ".md":
            parser.error("Укажите файл Markdown с расширением .md")
        write_document(store.transcript(args.job), "md", args.output)
        print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
