"""One bounded, lower-priority CPU/IO workload for an isolated realtime stand."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 2 * 3600 + 60:
        parser.error("bounded workload duration required")
    # Use the same lower-priority class as Builder workers. This fixture
    # never modifies a live workspace and repeatedly overwrites a small file.
    priority = "unconfirmed"
    try:
        if os.name == "nt":
            import psutil
            process = psutil.Process()
            process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            process.ionice(psutil.IOPRIO_LOW)
            priority = "below-normal/low-io"
        else:
            os.nice(10)
            priority = "nice+10"
    except Exception:
        pass
    block = b"\x5a" * (256 << 10)
    started = time.monotonic()
    cpu_started = time.process_time()
    iterations = written = 0
    with args.scratch.open("wb+") as stream:
        while time.monotonic() - started < args.seconds:
            if args.stop_file is not None and args.stop_file.is_file():
                break
            tick = time.monotonic()
            # At most one CPU, with an explicit cooperative duty cycle.
            while time.monotonic() - tick < 0.055:
                hashlib.sha256(block).digest()
                iterations += 1
            stream.seek(0)
            stream.write(block)
            stream.flush()
            os.fsync(stream.fileno())
            written += len(block)
            time.sleep(max(0, .1 - (time.monotonic() - tick)))
    print(json.dumps({"elapsed_s": time.monotonic() - started, "cpu_s": time.process_time() - cpu_started,
                      "hash_iterations": iterations, "bytes_written": written, "priority": priority}), flush=True)


if __name__ == "__main__":
    main()
