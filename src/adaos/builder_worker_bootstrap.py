"""Publish process liveness before importing the Builder execution stack."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import sys


def _apply_io_priority() -> str:
    """Lower this worker's I/O scheduling priority before heavy imports."""
    if os.name != "nt" or os.getenv("ADAOS_BUILDER_WORKER_LOW_IO") != "1":
        return "inherited"
    try:
        import psutil
        process = psutil.Process()
        process.ionice(psutil.IOPRIO_LOW)
        return "low" if process.ionice() == psutil.IOPRIO_LOW else "unconfirmed"
    except Exception:
        # The receipt distinguishes an actual OS observation from a request.
        return "unavailable"


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser()
    parser.add_argument('--session-id', required=True)
    parser.add_argument('--recover-validated-result', action='store_true')
    args = parser.parse_args(arguments)
    io_priority = _apply_io_priority()
    base = os.environ.get('ADAOS_BASE_DIR')
    if base:
        from adaos.services.builder.worker_identity import write_worker_handshake

        token = ''.join(c if c.isalnum() or c in '-_.' else '_' for c in args.session_id).strip('._') or 'automation'
        root = Path(base).resolve() / 'state/builder/automation_workers' / token
        write_worker_handshake(root, args.session_id, status='booting', io_priority=io_priority)
    previous = sys.argv
    try:
        sys.argv = ['adaos.services.builder.automation_worker', *arguments]
        runpy.run_module('adaos.services.builder.automation_worker', run_name='__main__')
    finally:
        sys.argv = previous


if __name__ == '__main__':
    main()
