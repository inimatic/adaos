"""Address a dependency through the existing committed runtime closure.

WorkspaceLock owns local package delivery. It is not a permission record,
and neither its global revision nor another Application's pin determines
who may invoke a shared component. A Trial's isolated copy has its own
WorkspaceLock. Never silently cross from that copy to production data.
"""
from __future__ import annotations

from collections import deque
from pathlib import Path
import stat
from typing import Any

from adaos.domain.artifact_release import ArtifactPackageRef, canonical_payload_digest
from adaos.domain.invocation import InvocationAdmissionError, RuntimeClosureProviderIdentity
from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock, trial_workspace_root


_MAX_LOCK_BYTES = 8 * 1024 * 1024
_MAX_CLOSURE_MEMBERS = 2048


def observe_runtime_closure_dependency(
    selected: Any, component_ref: str, workspace_root: Path,
) -> tuple[RuntimeClosureProviderIdentity, ArtifactPackageRef] | None:
    """Verify one exact dependency path and its delivery in the selected root.

    Absence of a Stable legacy lock is distinct from an inconsistent
    committed lock. Only the former may use another exact owner adapter.
    The returned witness is relevant to this dependency, not unrelated
    package/slot updates or an effective access decision.
    """
    identity = selected.identity
    project = selected.release.project_release
    root = Path(workspace_root)
    trial = identity.runtime_root_ref != "workspace"
    try:
        if trial:
            root = trial_workspace_root(root, identity.runtime_root_ref.removeprefix("trial:"))
        path = root / ".adaos/workspace.lock.json"
        try:
            observed = path.stat()
        except FileNotFoundError:
            if trial:
                raise InvocationAdmissionError("binding_unavailable", "trial_closure_missing")
            return None
        if not stat.S_ISREG(observed.st_mode) or observed.st_size > _MAX_LOCK_BYTES:
            raise InvocationAdmissionError("binding_unavailable", "runtime_closure_bounds")
        lock = load_workspace_lock(path)
        if lock is None:
            raise InvocationAdmissionError("binding_unavailable", "runtime_closure_changed")
    except InvocationAdmissionError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "runtime_closure_unavailable") from exc

    slots = [slot for slot in lock.slots if slot.project_id == project.project_id]
    if len(slots) != 1 or slots[0].release_digest != project.release_digest:
        raise InvocationAdmissionError("binding_mismatch", "runtime_closure_release_changed")
    owned = {item.key: (item.version, item.digest) for item in project.components}
    expected = {item.key: (item.version, item.package_digest) for item in project.resolved_dependencies}
    if component_ref not in expected or set(owned).intersection(expected):
        raise InvocationAdmissionError("binding_mismatch", "runtime_closure_dependency_invalid")
    expected.update(owned)
    if len(expected) > _MAX_CLOSURE_MEMBERS:
        raise InvocationAdmissionError("binding_unavailable", "runtime_closure_bounds")
    actual = {item.key: item for item in lock.components}

    def matches(ref: str) -> bool:
        package = actual.get(ref)
        return bool(package and (package.version, package.digest) == expected.get(ref))

    if not matches(component_ref):
        raise InvocationAdmissionError("binding_mismatch", "runtime_closure_package_changed")
    # Resolve an actual committed path rooted in the host release's exact
    # owned packages. A matching standalone package elsewhere in the
    # Workspace is not evidence of a binding to this invoking release.
    edges: dict[str, list[Any]] = {}
    for binding in lock.bindings:
        if (
            binding.consumer in expected and binding.dependency in expected
            and matches(binding.consumer) and matches(binding.dependency)
            and binding.package_digest == expected[binding.dependency][1]
        ):
            edges.setdefault(binding.consumer, []).append(binding)
    queue = deque((ref, ()) for ref in sorted(owned) if matches(ref))
    visited = {ref for ref, _ in queue}
    route = None
    while queue:
        ref, chain = queue.popleft()
        if ref == component_ref:
            route = chain
            break
        for binding in sorted(edges.get(ref, ()), key=lambda item: item.dependency):
            if binding.dependency not in visited:
                visited.add(binding.dependency)
                queue.append((binding.dependency, (*chain, binding)))
    if not route:
        raise InvocationAdmissionError("binding_unavailable", "runtime_closure_dependency_unbound")

    package = actual[component_ref]
    witness = canonical_payload_digest({
        "schema": "adaos.invocation.runtime_closure_binding.v1",
        "consumer": identity.application_id,
        "release_digest": identity.release_digest,
        "runtime_root_ref": identity.runtime_root_ref,
        "slot_id": slots[0].slot_id,
        "slot": slots[0].to_dict(),
        "package": package.to_dict(),
        "dependency_path": [item.to_dict() for item in route],
    })
    return RuntimeClosureProviderIdentity(
        identity.application_id, identity.release_digest, identity.runtime_root_ref, witness,
    ), package
