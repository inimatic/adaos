from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Mapping, Sequence, TypeVar, TYPE_CHECKING

from adaos.domain.project_deployment import (
    ComponentActivation,
    DeploymentOperation,
    DeploymentPlan,
    DeploymentRevision,
    ProjectDeployment,
    utc_now,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.runtime_paths import current_state_dir

if TYPE_CHECKING:
    from .activation_observation import ActivationObservations, ActivationTarget


class ProjectDeploymentStoreError(RuntimeError):
    pass


class ProjectDeploymentConflictError(ProjectDeploymentStoreError):
    def __init__(self, *, expected: int, observed: int) -> None:
        super().__init__(
            f"deployment revision conflict: expected {expected}, observed {observed}"
        )
        self.expected = expected
        self.observed = observed


_T = TypeVar("_T")
_OPERATION_TRANSITIONS = {
    "accepted": {"running", "cancelled", "failed"},
    "running": {"running", "succeeded", "partial", "failed", "uncertain", "cancelled"},
    "partial": {"running", "partial", "failed", "uncertain", "rolled_back"},
    "failed": {"rolled_back"},
    "uncertain": set(),
    "succeeded": set(),
    "rolled_back": set(),
    "cancelled": set(),
}


def _token(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _read_mapping(path: Path) -> dict[str, Any]:
    payload: Any = None
    error: OSError | json.JSONDecodeError | None = None
    for attempt in range(8):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            error = None
            break
        except json.JSONDecodeError as exc:
            error = exc
            break
        except OSError as exc:
            error = exc
            retryable = isinstance(exc, PermissionError) or getattr(
                exc, "winerror", None
            ) in {5, 32, 33}
            if not retryable or attempt == 7:
                break
            time.sleep(min(0.01 * (2**attempt), 0.25))
    if error is not None:
        raise ProjectDeploymentStoreError(
            f"cannot read deployment record {path.name}"
        ) from error
    if not isinstance(payload, Mapping):
        raise ProjectDeploymentStoreError(
            f"deployment record {path.name} is not an object"
        )
    return dict(payload)


def _encode_cursor(after: str) -> str:
    payload = json.dumps({"after": after}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None) -> str | None:
    token = str(cursor or "").strip()
    if not token:
        return None
    try:
        padding = "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(token + padding).decode("utf-8"))
    except Exception as exc:
        raise ProjectDeploymentStoreError("invalid inventory cursor") from exc
    if not isinstance(payload, Mapping) or set(payload) != {"after"}:
        raise ProjectDeploymentStoreError("invalid inventory cursor")
    after = str(payload.get("after") or "").strip()
    if not after:
        raise ProjectDeploymentStoreError("invalid inventory cursor")
    return after


def _page(
    values: Sequence[_T],
    *,
    key: Callable[[_T], str],
    cursor: str | None,
    limit: int,
) -> tuple[tuple[_T, ...], str | None]:
    size = max(1, min(int(limit), 200))
    after = _decode_cursor(cursor)
    ordered = sorted(values, key=key)
    if after is not None:
        ordered = [item for item in ordered if key(item) > after]
    selected = ordered[:size]
    next_cursor = None
    if len(ordered) > len(selected) and selected:
        next_cursor = _encode_cursor(key(selected[-1]))
    return tuple(selected), next_cursor


class ProjectDeploymentStore:
    """Durable desired/observed deployment journal with immutable revisions and plans."""

    def __init__(self, *, state_dir: Path | None = None) -> None:
        self.state_dir = Path(state_dir or current_state_dir()).expanduser().resolve()

    @property
    def root(self) -> Path:
        path = self.state_dir / "project_deployments"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def lock_path(self) -> Path:
        return self.root / ".mutation.lock"

    def _deployment_root(self, deployment_id: str) -> Path:
        return self.root / "deployments" / _token(deployment_id)

    def _operation_root(self, operation_id: str) -> Path:
        return self.root / "operations" / _token(operation_id)

    def operation_execution_lock_path(self, operation_id: str) -> Path:
        token = str(operation_id or "").strip()
        if not token:
            raise ProjectDeploymentStoreError("operation id is required")
        return self.root / "operation_execution" / f"{_token(token)}.lock"

    def _audit(self, event: str, **details: Any) -> None:
        payload = {
            "schema": "adaos.project.deployment_audit.v1",
            "event": str(event),
            "at": utc_now(),
            **details,
        }
        path = self.root / "audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())

    def append_audit(self, event: str, **details: Any) -> None:
        with mutation_lock(self.lock_path, timeout_s=30.0):
            self._audit(event, **details)

    def get_deployment(self, deployment_id: str) -> ProjectDeployment:
        path = self._deployment_root(deployment_id) / "current.json"
        if not path.is_file():
            raise FileNotFoundError(f"deployment not found: {deployment_id}")
        deployment = ProjectDeployment.from_mapping(_read_mapping(path))
        if deployment.deployment_id != deployment_id:
            raise ProjectDeploymentStoreError("deployment path identity mismatch")
        return deployment

    def save_deployment(
        self,
        desired: ProjectDeployment,
        *,
        expected_revision: int,
        actor_ref: str,
        reason: str,
    ) -> DeploymentRevision:
        from .catalog_observation import DEPLOYMENT_CATALOG, DeploymentCatalogObservationIndex

        with mutation_lock(self.lock_path, timeout_s=30.0):
            try:
                previous = self.get_deployment(desired.deployment_id)
            except FileNotFoundError:
                previous = None
            observed = previous.revision if previous is not None else 0
            if int(expected_revision) != observed:
                raise ProjectDeploymentConflictError(
                    expected=int(expected_revision), observed=observed
                )
            if desired.revision != observed + 1:
                raise ProjectDeploymentStoreError(
                    "desired revision must advance the current deployment by exactly one"
                )
            previous_digest = None
            if previous is not None:
                previous_digest = DeploymentRevision(
                    deployment_id=previous.deployment_id,
                    revision=previous.revision,
                    desired=previous,
                    actor_ref="system:recovered",
                    reason="derive previous digest",
                ).desired_digest
            revision = DeploymentRevision(
                deployment_id=desired.deployment_id,
                revision=desired.revision,
                desired=desired,
                previous_desired_digest=previous_digest,
                actor_ref=actor_ref,
                reason=reason,
            )
            root = self._deployment_root(desired.deployment_id)
            revision_path = root / "revisions" / f"{desired.revision:020d}.json"
            revision_exists = revision_path.exists()
            if revision_exists:
                existing = _read_mapping(revision_path)
                if existing != revision.to_dict():
                    raise ProjectDeploymentStoreError(
                        "immutable deployment revision already exists with different content"
                    )
            catalog = DeploymentCatalogObservationIndex(self) if previous is None else None
            token = catalog.begin(DEPLOYMENT_CATALOG) if catalog is not None else None
            if not revision_exists:
                atomic_write_json(revision_path, revision.to_dict())
            atomic_write_json(root / "current.json", desired.to_dict())
            if catalog is not None:
                catalog.finish(token, desired)
            self._audit(
                "deployment.revision.saved",
                deployment_id=desired.deployment_id,
                revision=desired.revision,
                desired_digest=revision.desired_digest,
                actor_ref=actor_ref,
            )
            return revision

    def list_deployments(
        self, *, cursor: str | None = None, limit: int = 50
    ) -> tuple[tuple[ProjectDeployment, ...], str | None]:
        from adaos.services.registry.owner_relation_observation import OwnerRelationObservationUnavailable
        from .catalog_observation import DEPLOYMENT_CATALOG, DeploymentCatalogObservationIndex

        size = min(200, max(1, int(limit)))
        after = _decode_cursor(cursor)
        try:
            observed = DeploymentCatalogObservationIndex(self).read(
                (DEPLOYMENT_CATALOG,), limit_per_scope=size + 1, after_ref=after,
            )
        except OwnerRelationObservationUnavailable:
            observed = None
        if observed is not None and not observed.unavailable:
            records = observed.records[DEPLOYMENT_CATALOG]
            if DEPLOYMENT_CATALOG not in observed.partial or len(records) > size:
                return _page(records, key=lambda item: item.deployment_id, cursor=cursor, limit=size)
        return _page(
            tuple(self._iter_current_deployments()),
            key=lambda item: item.deployment_id,
            cursor=cursor,
            limit=size,
        )

    def _iter_current_deployments(self) -> Iterator[ProjectDeployment]:
        root = self.root / "deployments"
        if root.is_dir():
            for path in root.glob("*/current.json"):
                deployment = ProjectDeployment.from_mapping(_read_mapping(path))
                if path.parent.name != _token(deployment.deployment_id):
                    raise ProjectDeploymentStoreError("deployment path identity mismatch")
                yield deployment

    def put_plan(self, plan: DeploymentPlan) -> DeploymentPlan:
        path = self.root / "plans" / f"{str(plan.plan_digest).split(':', 1)[1]}.json"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.exists():
                existing = DeploymentPlan.from_mapping(_read_mapping(path))
                if existing != plan:
                    raise ProjectDeploymentStoreError(
                        "immutable deployment plan already exists with different content"
                    )
                return existing
            atomic_write_json(path, plan.to_dict())
            self._audit(
                "deployment.plan.saved",
                deployment_id=plan.deployment_id,
                plan_digest=plan.plan_digest,
                expected_revision=plan.expected_revision,
                status=plan.status,
            )
        return plan

    def get_plan(self, plan_digest: str) -> DeploymentPlan:
        token = str(plan_digest or "")
        if not token.startswith("sha256:"):
            raise ProjectDeploymentStoreError("plan digest is invalid")
        path = self.root / "plans" / f"{token.split(':', 1)[1]}.json"
        if not path.is_file():
            raise FileNotFoundError(f"deployment plan not found: {plan_digest}")
        plan = DeploymentPlan.from_mapping(_read_mapping(path))
        if plan.plan_digest != plan_digest:
            raise ProjectDeploymentStoreError("deployment plan path identity mismatch")
        return plan

    def put_activation(self, activation: ComponentActivation) -> ComponentActivation:
        from .activation_observation import ActivationObservationIndex

        path = self.root / "activations" / f"{_token(activation.activation_id)}.json"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                previous = ComponentActivation.from_mapping(_read_mapping(path))
                immutable_identity = (
                    "activation_id",
                    "deployment_id",
                    "component_ref",
                    "node_id",
                    "release_digest",
                    "package_digest",
                    "generation",
                    "created_at",
                )
                if any(
                    getattr(previous, field) != getattr(activation, field)
                    for field in immutable_identity
                ):
                    raise ProjectDeploymentStoreError(
                        "component activation immutable identity changed"
                    )
            # The file remains authoritative. Fence a prepared observation
            # before committing it and resolve the exact obligation afterwards.
            observation = ActivationObservationIndex(self)
            token = observation.begin(activation.deployment_id)
            atomic_write_json(path, activation.to_dict())
            observation.finish(token, activation)
            self._audit(
                "deployment.activation.observed",
                deployment_id=activation.deployment_id,
                activation_id=activation.activation_id,
                component_ref=activation.component_ref,
                node_id=activation.node_id,
                generation=activation.generation,
                status=activation.status,
            )
        return activation

    def get_activation(self, activation_id: str) -> ComponentActivation:
        path = self.root / "activations" / f"{_token(activation_id)}.json"
        if not path.is_file():
            raise FileNotFoundError(f"component activation not found: {activation_id}")
        activation = ComponentActivation.from_mapping(_read_mapping(path))
        if activation.activation_id != activation_id:
            raise ProjectDeploymentStoreError(
                "component activation path identity mismatch"
            )
        return activation

    def activation_inventory_revision(self) -> tuple[int, int] | None:
        """Cheap generation observation: activation writes replace files atomically."""
        return self._inventory_directory_revision("activations")

    def operation_inventory_revision(self) -> tuple[int, int] | None:
        """Track operation directory membership; state updates replace the addressed current file."""
        return self._inventory_directory_revision("operations")

    def deployment_catalog_inventory_revision(self) -> tuple[int, int] | None:
        """Track deployment membership independently of native desired revisions."""
        return self._inventory_directory_revision("deployments")

    def _inventory_directory_revision(self, directory: str) -> tuple[int, int] | None:
        try:
            info = (self.root / directory).stat()
            if not stat.S_ISDIR(info.st_mode):
                return None
            return int(info.st_mtime_ns), int(info.st_ctime_ns)
        except FileNotFoundError:
            return (0, 0)
        except OSError:
            return None

    def iter_authoritative_activations(self) -> Iterator[ComponentActivation]:
        """Inventory/repair path only; ordinary addressed reads use observations."""
        root = self.root / "activations"
        if root.exists() and not root.is_dir():
            raise ProjectDeploymentStoreError("activation inventory is not a directory")
        if root.is_dir():
            for path in root.glob("*.json"):
                record = ComponentActivation.from_mapping(_read_mapping(path))
                if path.stem != _token(record.activation_id):
                    raise ProjectDeploymentStoreError("component activation path identity mismatch")
                yield record

    def observe_activations(
        self, deployment_ids: Sequence[str], *, limit_per_deployment: int = 200,
        require_addressed: bool = False, after_ref: str | None = None,
    ) -> ActivationObservations:
        from .activation_observation import ActivationObservationIndex, ActivationObservations, ActivationObservationUnavailable

        requested = tuple(sorted(set(deployment_ids)))
        limit = min(1000, max(1, int(limit_per_deployment)))
        if not requested:
            return ActivationObservations({})
        observed = ActivationObservationIndex(self).read(
            requested, limit_per_deployment=limit, after_ref=after_ref,
        )
        if observed is not None:
            return observed
        if require_addressed:
            raise ActivationObservationUnavailable("activation_observation_unprepared")
        # Migration compatibility only, before a current profile is prepared.
        # One pass for the entire batch, not one inventory pass per application
        # or per page of activation history. Pending/dirty prepared profiles
        # report unavailable instead of taking this path.
        return self._observe_authoritative_activation_pages(requested, limit, after_ref=after_ref)

    def observe_removal_activations(
        self, deployment_id: str, *, retained_components: Collection[str],
        removable_packages: Mapping[str, str], limit: int,
    ) -> tuple[ComponentActivation, ...] | None:
        from .activation_observation import ActivationObservationIndex, ActivationObservationUnavailable

        try:
            return ActivationObservationIndex(self).read_removal_candidates(
                deployment_id, retained_components=retained_components,
                removable_packages=removable_packages, limit=limit,
            )
        except ActivationObservationUnavailable:
            return None

    def observe_activation_target(
        self, node_id: str, component_ref: str, *, replacement_package: str | None = None,
    ) -> ActivationTarget:
        """Observe the current exact node/component generation and package predecessors."""
        from .activation_observation import ActivationObservationIndex, ActivationObservationUnavailable, ActivationTarget

        try:
            observed = ActivationObservationIndex(self).read_activation_target(
                node_id, component_ref, replacement_package=replacement_package,
            )
            if observed is not None:
                return observed
        except ActivationObservationUnavailable:
            pass
        generation = 0
        superseded = []
        for activation in self.iter_authoritative_activations():
            if activation.node_id != node_id or activation.component_ref != component_ref:
                continue
            generation = max(generation, activation.generation)
            if replacement_package is not None and activation.status == "active" and activation.package_digest != replacement_package:
                superseded.append(activation)
        return ActivationTarget(generation, tuple(sorted(superseded, key=lambda activation: activation.activation_id)))

    def _observe_authoritative_activation_pages(
        self, requested: tuple[str, ...], limit: int, *, after_ref: str | None = None,
    ) -> ActivationObservations:
        from .activation_observation import ActivationObservations

        records: dict[str, list[ComponentActivation]] = {identity: [] for identity in requested}
        for record in self.iter_authoritative_activations():
            if record.deployment_id in records and (after_ref is None or record.activation_id > after_ref):
                records[record.deployment_id].append(record)
        partial = frozenset(identity for identity, values in records.items() if len(values) > limit)
        return ActivationObservations(
            {identity: tuple(sorted(values, key=lambda record: record.activation_id)[:limit])
             for identity, values in records.items()},
            partial=partial, profile="legacy_unprepared",
        )

    def observe_activation_pages(
        self, deployment_ids: Sequence[str], *, limit_per_deployment: int, after_ref: str | None = None,
    ) -> ActivationObservations:
        """Read exact page boundaries for the operator projection."""
        from .activation_observation import ActivationObservations, ActivationObservationUnavailable

        requested = tuple(sorted(set(deployment_ids)))
        limit = min(200, max(1, int(limit_per_deployment)))
        try:
            observed = self.observe_activations(requested, limit_per_deployment=limit + 1, after_ref=after_ref)
        except ActivationObservationUnavailable:
            return self._observe_authoritative_activation_pages(requested, limit, after_ref=after_ref)
        # A partial cut can indicate uncertainty in the owner, or one more
        # current record. Report pagination only when the extra record proves it.
        if observed.unavailable or any(len(observed.records.get(identity, ())) <= limit for identity in observed.partial):
            return self._observe_authoritative_activation_pages(requested, limit, after_ref=after_ref)
        return ActivationObservations(
            {identity: values[:limit] for identity, values in observed.records.items()},
            partial=frozenset(identity for identity, values in observed.records.items() if len(values) > limit),
            profile=observed.profile,
        )

    def list_activations(
        self,
        *,
        deployment_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[tuple[ComponentActivation, ...], str | None]:
        if deployment_id is not None:
            page = self.observe_activation_pages(
                (deployment_id,), limit_per_deployment=limit, after_ref=_decode_cursor(cursor),
            )
            records = page.records[deployment_id]
            next_cursor = _encode_cursor(records[-1].activation_id) if deployment_id in page.partial else None
            return records, next_cursor
        return _page(
            tuple(self.iter_authoritative_activations()),
            key=lambda item: item.activation_id,
            cursor=cursor,
            limit=limit,
        )

    def find_operation_by_idempotency(
        self, idempotency_key: str
    ) -> DeploymentOperation | None:
        path = self.root / "operation_idempotency" / f"{_token(idempotency_key)}.json"
        if not path.is_file():
            return None
        pointer = _read_mapping(path)
        if pointer.get("idempotency_key") != idempotency_key:
            raise ProjectDeploymentStoreError("operation idempotency pointer mismatch")
        operation_id = str(pointer.get("operation_id") or "")
        return self.get_operation(operation_id)

    def create_operation(self, operation: DeploymentOperation) -> DeploymentOperation:
        from .operation_observation import OperationObservationIndex

        with mutation_lock(self.lock_path, timeout_s=30.0):
            existing = self.find_operation_by_idempotency(operation.idempotency_key)
            if existing is not None:
                if (
                    existing.deployment_id != operation.deployment_id
                    or existing.plan_digest != operation.plan_digest
                    or existing.kind != operation.kind
                ):
                    raise ProjectDeploymentStoreError(
                        "idempotency key is already bound to another deployment operation"
                    )
                return existing
            root = self._operation_root(operation.operation_id)
            if (root / "current.json").exists():
                raise ProjectDeploymentStoreError(
                    "deployment operation id already exists"
                )
            # Only creation changes the deployment-to-operation relation.
            # Native progress updates keep this identity immutable.
            observation = OperationObservationIndex(self)
            token = observation.begin(operation.deployment_id)
            atomic_write_json(root / "history" / "000001.json", operation.to_dict())
            atomic_write_json(root / "current.json", operation.to_dict())
            atomic_write_json(
                self.root
                / "operation_idempotency"
                / f"{_token(operation.idempotency_key)}.json",
                {
                    "schema": "adaos.project.deployment_operation_pointer.v1",
                    "idempotency_key": operation.idempotency_key,
                    "operation_id": operation.operation_id,
                },
            )
            observation.finish(token, operation)
            self._audit(
                "deployment.operation.created",
                operation_id=operation.operation_id,
                deployment_id=operation.deployment_id,
                plan_digest=operation.plan_digest,
                kind=operation.kind,
            )
            return operation

    def get_operation(self, operation_id: str) -> DeploymentOperation:
        path = self._operation_root(operation_id) / "current.json"
        if not path.is_file():
            raise FileNotFoundError(f"deployment operation not found: {operation_id}")
        operation = DeploymentOperation.from_mapping(_read_mapping(path))
        if operation.operation_id != operation_id:
            raise ProjectDeploymentStoreError(
                "deployment operation path identity mismatch"
            )
        return operation

    def put_operation_authorization(
        self,
        operation_id: str,
        authorization: Mapping[str, Any],
    ) -> dict[str, Any]:
        root = self._operation_root(operation_id)
        payload = dict(authorization)
        if payload.get("operation_id") != operation_id:
            raise ProjectDeploymentStoreError(
                "deployment operation authorization identity mismatch"
            )
        path = root / "authorization.json"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                existing = _read_mapping(path)
                if existing != payload:
                    raise ProjectDeploymentStoreError(
                        "deployment operation authorization is immutable"
                    )
                return existing
            atomic_write_json(path, payload)
        return payload

    def get_operation_authorization(self, operation_id: str) -> dict[str, Any]:
        path = self._operation_root(operation_id) / "authorization.json"
        if not path.is_file():
            raise FileNotFoundError(
                f"deployment operation authorization not found: {operation_id}"
            )
        payload = _read_mapping(path)
        if payload.get("operation_id") != operation_id:
            raise ProjectDeploymentStoreError(
                "deployment operation authorization identity mismatch"
            )
        return payload

    def list_incomplete_operations(
        self, *, limit: int = 100
    ) -> tuple[DeploymentOperation, ...]:
        records: list[DeploymentOperation] = []
        root = self.root / "operations"
        if root.is_dir():
            for path in root.glob("*/current.json"):
                record = DeploymentOperation.from_mapping(_read_mapping(path))
                if record.state in {"accepted", "running"}:
                    records.append(record)
        records.sort(key=lambda item: (item.updated_at, item.operation_id))
        return tuple(records[: max(1, min(int(limit), 1000))])

    def update_operation(
        self,
        operation: DeploymentOperation,
        *,
        expected_state: str,
    ) -> DeploymentOperation:
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = self.get_operation(operation.operation_id)
            if current.state != expected_state:
                raise ProjectDeploymentStoreError(
                    f"operation state conflict: expected {expected_state}, observed {current.state}"
                )
            immutable_identity = (
                "operation_id",
                "deployment_id",
                "plan_digest",
                "kind",
                "expected_revision",
                "idempotency_key",
                "created_at",
            )
            if any(
                getattr(current, field) != getattr(operation, field)
                for field in immutable_identity
            ):
                raise ProjectDeploymentStoreError(
                    "deployment operation immutable identity changed"
                )
            allowed = _OPERATION_TRANSITIONS.get(current.state, set())
            if operation.state != current.state and operation.state not in allowed:
                raise ProjectDeploymentStoreError(
                    f"invalid deployment operation transition {current.state}->{operation.state}"
                )
            history_root = self._operation_root(operation.operation_id) / "history"
            sequence = len(list(history_root.glob("*.json"))) + 1
            state_transition = operation.state != current.state
            atomic_write_json(
                history_root / f"{sequence:06d}.json", operation.to_dict()
            )
            atomic_write_json(
                self._operation_root(operation.operation_id) / "current.json",
                operation.to_dict(),
            )
            # Same-state phase checkpoints are already preserved as immutable
            # operation history.  Duplicating each of them into the fsync-backed
            # audit stream adds no authority or recovery information and causes
            # severe write amplification on edge-node storage.  Keep the audit
            # record for actual lifecycle transitions.
            if state_transition:
                self._audit(
                    "deployment.operation.updated",
                    operation_id=operation.operation_id,
                    deployment_id=operation.deployment_id,
                    state=operation.state,
                    uncertain=operation.uncertain,
                )
            return operation

    def list_operations(
        self,
        *,
        deployment_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[tuple[DeploymentOperation, ...], str | None]:
        if deployment_id is not None:
            return self.observe_operation_pages(
                (deployment_id,), limit_per_deployment=limit, cursor=cursor,
            )[deployment_id]
        return _page(
            tuple(self._iter_current_operations()),
            key=lambda item: item.operation_id,
            cursor=cursor,
            limit=limit,
        )

    def observe_operation_pages(
        self, deployment_ids: Sequence[str], *, limit_per_deployment: int, cursor: str | None = None,
    ) -> dict[str, tuple[tuple[DeploymentOperation, ...], str | None]]:
        from adaos.services.registry.owner_relation_observation import OwnerRelationObservationUnavailable
        from .operation_observation import OperationObservationIndex

        records: dict[str, list[DeploymentOperation]] = {identity: [] for identity in deployment_ids}
        if not records:
            return {}
        limit = min(200, max(1, int(limit_per_deployment)))
        after = _decode_cursor(cursor)
        try:
            observed = OperationObservationIndex(self).read(tuple(records), limit_per_scope=limit + 1, after_ref=after)
        except OwnerRelationObservationUnavailable:
            observed = None
        if (observed is not None and not observed.unavailable
                and all(len(observed.records[identity]) > limit for identity in observed.partial)):
            return {
                identity: _page(values, key=lambda operation: operation.operation_id, cursor=cursor, limit=limit)
                for identity, values in observed.records.items()
            }
        # An unprepared, interrupted or dirty relation retains the existing
        # native observation of the requested page.
        for record in self._iter_current_operations():
            if record.deployment_id in records:
                records[record.deployment_id].append(record)
        return {
            identity: _page(values, key=lambda operation: operation.operation_id, cursor=cursor, limit=limit)
            for identity, values in records.items()
        }

    def _iter_current_operations(self) -> Iterator[DeploymentOperation]:
        root = self.root / "operations"
        if root.is_dir():
            for path in root.glob("*/current.json"):
                operation = DeploymentOperation.from_mapping(_read_mapping(path))
                if path.parent.name != _token(operation.operation_id):
                    raise ProjectDeploymentStoreError("deployment operation path identity mismatch")
                yield operation


__all__ = [
    "ProjectDeploymentConflictError",
    "ProjectDeploymentStore",
    "ProjectDeploymentStoreError",
]
