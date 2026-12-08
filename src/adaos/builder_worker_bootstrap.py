"""Publish process liveness before importing the Builder execution stack."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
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
        from adaos.services.builder.worker_identity import worker_core_identity, worker_runtime_identity
        identity = worker_core_identity()
        expected = os.environ.get('ADAOS_BUILDER_WORKER_CORE_IDENTITY')
        if expected and json.loads(expected) != identity:
            raise RuntimeError('automation worker Core identity mismatch before importing worker')
        token = ''.join(c if c.isalnum() or c in '-_.' else '_' for c in args.session_id).strip('._') or 'automation'
        root = Path(base).resolve() / 'state/builder/automation_workers' / token
        root.mkdir(parents=True, exist_ok=True)
        (root / 'ready.json').write_text(json.dumps({
            'schema': 'adaos.builder.automation_worker_ready.v1',
            'session_id': args.session_id, 'status': 'booting', 'pid': os.getpid(),
            'core_identity': identity, 'runtime_identity': worker_runtime_identity(),
            'io_priority': io_priority,
            'recorded_at': datetime.now(timezone.utc).isoformat(),
        }) + '\n', encoding='utf-8')
    previous = sys.argv
    try:
        sys.argv = ['adaos.services.builder.automation_worker', *arguments]
        runpy.run_module('adaos.services.builder.automation_worker', run_name='__main__')
    finally:
        sys.argv = previous


if __name__ == '__main__':
    main()
