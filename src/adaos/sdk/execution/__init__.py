"""Provider-neutral, owner-scoped execution SDK for skills."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from adaos.domain.execution import (
    AcceleratorAllocation,
    AcceleratorInventory,
    CheckpointManifest,
    ExecutionAttempt,
    ExecutionBudget,
    ExecutionDeterminism,
    ExecutionNetworkPolicy,
    ExecutionResourceRequest,
    ExecutionSpec,
    PreemptionPolicy,
)
from adaos.domain.runtime_bindings import ContentRef
from adaos.sdk.core._ctx import require_ctx
from adaos.services.execution.service import ExecutionService
from adaos.services.policy.skill_capabilities import require_skill_capability


def _admitted() -> Any:
    ctx = require_ctx("sdk.execution")
    require_skill_capability(ctx, "execution.jobs")
    return ctx


def spec(
    spec_id: str,
    command: Sequence[str],
    *,
    working_directory: str | Path | None = None,
    data_owner_ref: str | None = None,
    trial_id: str | None = None,
    run_id: str | None = None,
    sample_generation: int = 0,
    package_ref: ContentRef | None = None,
    code_digest: str | None = None,
    environment_digest: str | None = None,
    environment: Mapping[str, str] | None = None,
    secret_refs: Sequence[str] = (),
    resources: ExecutionResourceRequest | None = None,
    network: ExecutionNetworkPolicy | None = None,
    determinism: ExecutionDeterminism | None = None,
    budget: ExecutionBudget | None = None,
    inputs: Sequence[ContentRef] = (),
    expected_outputs: Sequence[str] = (),
    checkpoint: CheckpointManifest | None = None,
    preemption: PreemptionPolicy | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> ExecutionSpec:
    ctx = _admitted()
    current = ctx.skill_ctx.get()
    skill_name = str(getattr(current, "name", "") or "").strip()
    if not skill_name:
        raise RuntimeError("execution SDK requires an active skill context")
    return ExecutionSpec(
        spec_id=spec_id,
        owner_ref=f"skill:{skill_name}",
        data_owner_ref=data_owner_ref,
        command=tuple(str(item) for item in command),
        working_directory=str(working_directory or current.path),
        trial_id=trial_id,
        run_id=run_id,
        sample_generation=sample_generation,
        package_ref=package_ref,
        code_digest=code_digest,
        environment_digest=environment_digest,
        environment=dict(environment or {}),
        secret_refs=tuple(secret_refs),
        resources=resources or ExecutionResourceRequest(),
        network=network or ExecutionNetworkPolicy(),
        determinism=determinism or ExecutionDeterminism(),
        budget=budget or ExecutionBudget(),
        inputs=tuple(inputs),
        expected_outputs=tuple(expected_outputs),
        checkpoint=checkpoint,
        preemption=preemption or PreemptionPolicy(),
        metadata=dict(metadata or {}),
    )


def submit(value: ExecutionSpec, *, idempotency_key: str) -> ExecutionAttempt:
    ctx = _admitted()
    return ExecutionService(ctx).submit(value, idempotency_key=idempotency_key)


def python_spec(
    spec_id: str,
    module: str,
    arguments: Sequence[str] = (),
    *,
    environment: Mapping[str, str] | None = None,
    **spec_options: Any,
) -> ExecutionSpec:
    """Prepare ``python -m module`` with the calling tool's prepared dependencies.

    The remaining options are those of ``execution.spec``, including run_id,
    resources and budget. The worker can use ``sdk.skill_env.skill_data_root_path``
    for its durable state. The provider supplies the owner data environment.
    """
    if not all(part.isidentifier() for part in module.split(".")):
        raise ValueError("execution worker requires a dotted Python module name")
    from adaos.services.execution.python_runtime import current_python_runtime

    ctx = _admitted()
    interpreter, imports = current_python_runtime(Path(ctx.skill_ctx.get().path))
    process_environment = dict(environment or {})
    if "PYTHONPATH" in process_environment:
        raise ValueError("execution.python_spec binds PYTHONPATH to the active skill runtime")
    process_environment["PYTHONPATH"] = imports
    return spec(spec_id, (interpreter, "-m", module, *arguments), environment=process_environment, **spec_options)


def capabilities() -> dict[str, Any]:
    """Describe the executor currently admitted for the calling skill."""

    ctx = _admitted()
    return ExecutionService(ctx).capabilities()


def local_capacity() -> dict[str, int | float]:
    """Read CPU core count, CPU load and available memory on the current node."""
    return ExecutionService(_admitted()).local_capacity()


def observations(attempt_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Inspect up to 32 owned attempts and resource samples grouped by node.

    Each node reports CPU and optional GPU telemetry. Accelerator observations
    describe the host. An attempt's accelerator_ids indicate actual allocation.
    A null accelerator list means GPU telemetry is unavailable on that node.
    """
    return ExecutionService(_admitted()).observations(tuple(attempt_ids))


def reconcile(attempt_id: str) -> ExecutionAttempt:
    ctx = _admitted()
    return ExecutionService(ctx).reconcile(attempt_id)


def cancel(attempt_id: str) -> ExecutionAttempt:
    ctx = _admitted()
    return ExecutionService(ctx).cancel(attempt_id)


__all__ = [
    "AcceleratorAllocation",
    "AcceleratorInventory",
    "CheckpointManifest",
    "ContentRef",
    "ExecutionAttempt",
    "ExecutionBudget",
    "ExecutionDeterminism",
    "ExecutionNetworkPolicy",
    "ExecutionResourceRequest",
    "ExecutionSpec",
    "PreemptionPolicy",
    "cancel",
    "capabilities",
    "local_capacity",
    "observations",
    "python_spec",
    "reconcile",
    "spec",
    "submit",
]
