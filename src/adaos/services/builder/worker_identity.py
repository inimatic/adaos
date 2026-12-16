"""Keep detached orchestration on the launching Core, not the editable checkout."""

from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys


def worker_core_identity() -> dict[str, str]:
    package = Path(__file__).resolve().parents[2]
    files = {
        'worker_sha256': package / 'services/builder/automation_worker.py',
        'orchestrator_sha256': package / 'services/builder/automation.py',
        'ui_catalog_sha256': package / 'abi/ui.capability_catalog.v1.json',
    }
    return {
        'source_root': str(package.parent),
        **{key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in files.items()},
    }


def worker_runtime_identity() -> dict:
    try:
        automation = importlib.metadata.version('adaos-automation')
    except importlib.metadata.PackageNotFoundError:
        automation = None
    return {'python_executable': sys.executable, 'python_prefix': sys.prefix,
            'automation_version': automation}


def write_worker_handshake(worker_root: Path, session_id: str, *, status: str, io_priority: str | None = None) -> None:
    import psutil

    from adaos.services.artifact_pipeline.storage import atomic_write_json

    identity = worker_core_identity()
    expected = (os.getenv('ADAOS_BUILDER_WORKER_CORE_IDENTITY') or '').strip()
    if expected and json.loads(expected) != identity:
        raise RuntimeError('automation worker Core identity mismatch before readiness handshake')
    try:
        create_time = psutil.Process().create_time()
    except (psutil.Error, OSError):
        create_time = None
    payload = {
        'schema': 'adaos.builder.automation_worker_ready.v1',
        'session_id': str(session_id),
        'status': status,
        'pid': os.getpid(),
        'create_time': create_time,
        'core_identity': identity,
        'runtime_identity': worker_runtime_identity(),
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    }
    if io_priority is not None:
        payload['io_priority'] = io_priority
    atomic_write_json(worker_root / 'ready.json', payload)
