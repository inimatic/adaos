import json
import os
import subprocess
import sys

import pytest

from adaos.services.process_resource_policy import protected_creationflags


def test_protected_creation_flags_are_normal_not_realtime():
    expected = subprocess.NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    assert protected_creationflags() == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows priority classes")
def test_protected_windows_process_normalizes_inherited_cpu_and_io():
    # Only the child process is modified, never the test runner or live node.
    code = """
import json, psutil
from adaos.services.process_resource_policy import ensure_protected_process_priority
p = psutil.Process()
p.ionice(psutil.IOPRIO_LOW)
before = {'cpu': int(p.nice()), 'io': int(p.ionice())}
after = ensure_protected_process_priority('fixture')
print(json.dumps({'before': before, 'after': after}))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["before"] == {"cpu": 16384, "io": 1}
    assert receipt["after"]["ok"], receipt
    assert receipt["after"]["cpu_priority"] == 32
    assert receipt["after"]["io_priority"] == 2
    assert receipt["after"]["memory_priority"] == 5
