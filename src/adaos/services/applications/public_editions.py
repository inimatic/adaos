
"""Observe distributor channel identities separately from installed editions and publication receipts."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from threading import Lock
from time import monotonic

import httpx

from adaos.services.root.client import RootHttpError


_recent = OrderedDict()
_lock = Lock()


def observe_public_channels(project_id, registry, *, scope=None, reuse_recent=False):
    """Share a short verified observation across views; explicit edition reads refresh it."""
    cache_key = (scope, registry.client.base_url, registry.source_branch, project_id) if scope else None
    started = monotonic()
    if cache_key and reuse_recent:
        with _lock:
            cached = _recent.get(cache_key)
            if cached and started - cached[0] < 3:
                _recent.move_to_end(cache_key)
                return deepcopy(cached[1])
    channels = {}
    for name in ("stable", "prerelease"):
        try:
            pointer = registry.get_channel(project_id, name, timeout=3.0)
        except RootHttpError as exc:
            missing = (exc.status_code == 404 and
                       (exc.error_code or str(exc)) in {"channel_not_found", "errors.channel_not_found"})
            channels[name] = {"state": "absent" if missing else "unavailable"}
        except (OSError, RuntimeError, ValueError, httpx.TransportError):
            channels[name] = {"state": "unavailable"}
        else:
            channels[name] = {"state": "published", "release": {
                "version": pointer.release.rsplit("@", 1)[1], "release_digest": pointer.release_digest,
                "source_commit": pointer.source_revision, "published_at": pointer.updated_at}}
    if cache_key:
        with _lock:
            cached = _recent.get(cache_key)
            if cached and cached[0] > started:
                return channels
            _recent.pop(cache_key, None)
            if all(item["state"] != "unavailable" for item in channels.values()):
                _recent[cache_key] = (started, deepcopy(channels))
                if len(_recent) > 128:
                    _recent.popitem(last=False)
    return channels
