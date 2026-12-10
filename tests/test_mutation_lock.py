"""The owner lock deadline includes both process and cross-process waiting."""
import threading
import time

import pytest

from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock


def test_thread_wait_obeys_same_mutation_lock_deadline(tmp_path):
    path = tmp_path / "owner.lock"
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with mutation_lock(path):
            ready.set()
            release.wait(5)

    owner = threading.Thread(target=hold)
    owner.start()
    assert ready.wait(3)
    try:
        started = time.monotonic()
        with pytest.raises(MutationLockTimeout):
            with mutation_lock(path, timeout_s=0.08):
                pytest.fail("another thread still owns the physical runtime")
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        owner.join(4)
    assert not owner.is_alive()
    with mutation_lock(path, timeout_s=0.3):
        with mutation_lock(path, timeout_s=0.0):
            pass
