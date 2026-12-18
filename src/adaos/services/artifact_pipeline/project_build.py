from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version
from adaos.services.development_source_admission import source_write_admission, assert_project_ownership


def _source_admission(function):
    @wraps(function)
    def guarded(*, project_dir, workspace_root, **kwargs):
        with source_write_admission(Path(workspace_root) / "projects"):
            assert_project_ownership(Path(workspace_root) / "projects", _read_yaml(Path(project_dir) / "project.yaml"))
            return function(project_dir=project_dir, workspace_root=workspace_root, **kwargs)
    return guarded

from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    WorkspaceLock,
    canonical_payload_digest,
)

from .channels import ReleaseRepository
from .packages import (
    BuiltArtifactPackage,
    ContentAddressedPackageStore,
    artifact_source_snapshot,
    build_artifact_package,
)
from .releases import (
    DependencyRequirement,
    PackageCatalog,
    ReleasePlan,
    build_project_release,
    normalize_version_spec,
    parse_artifact_requirements,
)


class ProjectReleaseBuildError(RuntimeError):
    pass


_COMPONENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
DEV_PROJECT_RELEASE_BUILDER = "adaos.dev.project.push"


def project_release_build_evidence(
    source_revision: str,
    *,
    builder: str = DEV_PROJECT_RELEASE_BUILDER,
) -> dict[str, str]:
    return {
        "schema": "adaos.artifact.project_release_build_evidence.v1",
        "source_revision": str(source_revision),
        "builder": str(builder),
    }


@dataclass(frozen=True, slots=True)
class ProjectReleaseBuildResult:
    plan: ReleasePlan
    release_path: Path
    package_paths: tuple[Path, ...]

    def to_dict(self) -> dict[str, Any]:
        release = self.plan.release
        return {
            "ok": True,
            "schema": "adaos.artifact.project_release_build.v1",
            "project_id": release.project_id,
            "version": release.version,
            "release_digest": release.release_digest or release.computed_digest(),
            "release_path": str(self.release_path),
            "packages": [item.to_dict() for item in self.plan.packages],
            "package_paths": [str(item) for item in self.package_paths],
            "composition_lock": release.composition_lock.to_dict()
            if release.composition_lock is not None
            else None,
        }


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ProjectReleaseBuildError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise ProjectReleaseBuildError(f"manifest must contain an object: {path}")
    return dict(value)


def _component_ref(value: str) -> tuple[str, str]:
    kind, separator, artifact_id = str(value or "").strip().partition(":")
    if (
        separator != ":"
        or kind not in {"skill", "scenario"}
        or not _COMPONENT_ID_RE.fullmatch(artifact_id)
    ):
        raise ProjectReleaseBuildError(f"unsupported component ref: {value!r}")
    return kind, artifact_id


def _component_manifest_name(kind: str) -> str:
    return "skill.yaml" if kind == "skill" else "scenario.yaml"


def review_project_composition(*, project_dir: Path, workspace_root: Path,
                               active_workspace_lock: WorkspaceLock | None = None) -> dict[str, Any]:
    """Compare mutable Project declarations with source requirements and active pins.

    This is a review, never an implicit dependency upgrade or deletion. An
    intentional isolated Trial may retain an older dependency; normal Candidate
    preparation must resolve the drift before advertising a promotable Beta.
    """
    from adaos.sdk.developer.compositions import normalized_definition
    definition = normalized_definition(_read_yaml(Path(project_dir) / 'project.yaml'))
    workspace = Path(workspace_root).resolve()
    requirements = set()
    manifests = {}
    for owned in definition['components']['owned']:
        kind, _ = _component_ref(owned['ref'])
        root = _component_root(workspace, owned['ref'])
        manifest = _read_yaml(root / _component_manifest_name(kind))
        manifests[owned['ref']] = canonical_payload_digest(manifest)
        requirements.update(item.key for item in parse_artifact_requirements(manifest, kind=kind))
    active = {item.key: item for item in active_workspace_lock.components} if active_workspace_lock else {}
    dependencies = []
    findings = []
    for item in definition['components']['dependencies']:
        ref, spec = item['ref'], str(item.get('version') or '')
        package = active.get(ref)
        row = {'ref': ref, 'declared_version': spec, 'source_required': ref in requirements,
               'active_version': package.version if package else None}
        dependencies.append(row)
        if package and Version(package.version) not in SpecifierSet(normalize_version_spec(spec)):
            findings.append({**row, 'code': 'DeclaredDependencyVersionDrift',
                'review_action': 'review_version' if ref in requirements else 'review_removal'})
    report = {'schema': 'adaos.project.composition_review.v1', 'project_id': definition['id'],
        'manifest_digest': canonical_payload_digest(definition), 'source_manifests': manifests,
        'dependencies': dependencies, 'findings': findings, 'requires_review': bool(findings),
        'read_only': True}
    report['review_digest'] = canonical_payload_digest(report)
    return report


def _validate_activation_assessment(built: BuiltArtifactPackage) -> None:
    """Reject stale declared compiler evidence before publishing a new release.

    Historical packages and manifests without an assessment remain readable.
    Check the packaged bytes, not a second read of mutable DEV or platform line
    endings. Never silently rewrite a source assertion while packaging it.
    """
    if built.ref.kind != "skill":
        return
    from adaos.services.skill.activation_assessment import (
        inspect_handler_activation_source,
        recommended_activation,
    )

    with zipfile.ZipFile(io.BytesIO(built.archive_bytes)) as archive:
        manifest = yaml.safe_load(archive.read("skill.yaml")) or {}
        runtime = manifest.get("runtime") or {}
        activation = runtime.get("activation") or {}
        if not isinstance(activation, Mapping) or "assessment" not in activation:
            return
        try:
            profile = inspect_handler_activation_source(
                archive.read("handlers/main.py"), filename=built.ref.key
            )
        except (KeyError, SyntaxError, UnicodeError) as exc:
            raise ProjectReleaseBuildError(
                f"cannot verify activation assessment for {built.ref.key}"
            ) from exc
        expected = recommended_activation(manifest, profile)
        if activation.get("assessment") != expected["assessment"] or any(
            activation.get(key) != expected[key]
            for key in ("mode", "startup_allowed", "background_refresh")
        ):
            raise ProjectReleaseBuildError(
                f"stale activation assessment for {built.ref.key}; "
                "re-emit compiler assessment from canonical handler bytes"
            )


def _validate_application_tool_permissions(
    built: BuiltArtifactPackage, permission_profile: Any
) -> None:
    """Check the same permission mapping used by the runtime before admission."""
    if built.ref.kind != "skill" or not isinstance(permission_profile, Mapping):
        return
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.skill.tool_contract import _application_access, _governance_side_effects

    declared = {
        str(item.get("id") or "").strip().lower()
        for field in ("required", "optional")
        for item in permission_profile.get(field) or ()
        if isinstance(item, Mapping)
    }
    with zipfile.ZipFile(io.BytesIO(built.archive_bytes)) as archive:
        manifest = yaml.safe_load(archive.read("skill.yaml")) or {}
    raw = manifest.get("tools") or ()
    tools = raw.items() if isinstance(raw, Mapping) else (
        (item.get("name"), item) for item in raw if isinstance(item, Mapping)
    )
    exports = (manifest.get("exports") or {}).get("tools")
    for name, spec in tools:
        if not isinstance(spec, Mapping) or exports and name not in exports:
            continue
        effects = _governance_side_effects(dict(spec))
        access = _application_access(dict(spec))
        # Older source contracts can leave effects to their handler compiler.
        if not effects and not access:
            continue
        raw_permissions = spec.get("permissions") or ()
        if isinstance(raw_permissions, Mapping):
            permissions = tuple(raw_permissions.get("required") or ()) + tuple(raw_permissions.get("optional") or ())
        else:
            permissions = tuple(raw_permissions)
        permission, _ = ApplicationAccessManagementService.runtime_permission(
            side_effects=str(effects or ""),
            application_access=access if isinstance(access, Mapping) else {},
            component_capabilities=permissions,
        )
        required = {str(item).strip().lower() for item in permissions if str(item).strip()}
        if permission:
            required.add(permission)
        missing = sorted(required - declared)
        if missing:
            raise ProjectReleaseBuildError(
                f"Application permission profile does not admit {built.ref.key}:{name}: "
                + ", ".join(missing)
                + "; declare the tool's precise application_access mapping and permissions"
            )


def validate_project_webui_inputs(plan: ReleasePlan, read_archive: Callable[[str], bytes]) -> int:
    """Validate a newly built or retained immutable release with the current Core."""
    from .webui_inputs import webui_input_problem, webui_tool_inputs

    dependencies = {(item.consumer, item.dependency): item.package_digest for item in plan.bindings}
    owned = plan.release.components
    owned_skills = {item.key: item.digest for item in owned if item.kind == "skill"}
    manifests: dict[str, dict[str, Any]] = {}
    problems = []
    checked = 0
    for component in owned:
        with zipfile.ZipFile(io.BytesIO(read_archive(component.digest))) as archive:
            if "webui.json" not in archive.namelist():
                continue
            webui = json.loads(archive.read("webui.json"))
        for path, target, arguments, unresolved in webui_tool_inputs(webui):
            skill, separator, tool = target.partition(".")
            if not separator:
                continue
            ref = f"skill:{skill}"
            digest = dependencies.get((component.key, ref)) or owned_skills.get(ref)
            if not digest:
                # Ambient and cross-Project operations have no component
                # declaration in this exact closure.
                continue
            if digest not in manifests:
                with zipfile.ZipFile(io.BytesIO(read_archive(digest))) as archive:
                    manifests[digest] = yaml.safe_load(archive.read("skill.yaml")) or {}
            checked += 1
            if problem := webui_input_problem(manifests[digest], tool, arguments, unresolved):
                problems.append(f"{component.key} webui.json {path} → {target}: {problem}")
    if problems:
        raise ProjectReleaseBuildError("Packaged WebUI tool inputs are incompatible:\n" + "\n".join(problems))
    return checked


def _component_manifest_id(root: Path, kind: str) -> str:
    manifest = _read_yaml(root / _component_manifest_name(kind))
    return str(manifest.get("id") or manifest.get("name") or root.name)


def _component_root(workspace_root: Path, ref: str) -> Path:
    kind, artifact_id = _component_ref(ref)
    collection_root = workspace_root / ("skills" if kind == "skill" else "scenarios")
    root = (collection_root / artifact_id).resolve()
    if workspace_root not in root.parents or not root.is_dir():
        matches: list[Path] = []
        for candidate in sorted(collection_root.glob("*")):
            if not candidate.is_dir() or candidate.name.startswith("."):
                continue
            manifest_path = candidate / _component_manifest_name(kind)
            if not manifest_path.is_file():
                continue
            try:
                manifest_id = _component_manifest_id(candidate, kind)
            except ProjectReleaseBuildError:
                continue
            if manifest_id == artifact_id:
                resolved = candidate.resolve()
                if workspace_root in resolved.parents:
                    matches.append(resolved)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ProjectReleaseBuildError(
                f"component source is ambiguous for {ref}: "
                + ", ".join(str(item) for item in matches)
            )
        raise ProjectReleaseBuildError(f"component source is unavailable: {ref}")
    return root


def _source_ref(base: ArtifactSourceRef, scope: str) -> ArtifactSourceRef:
    # A complete Project checkpoint contains a virtual Workspace below source/.
    # Preserve that exact remote prefix in every package/release projection.
    if len(base.path_scope) == 1 and re.fullmatch(
        r'subnets/[^/]+/nodes/[^/]+/projects/[^/]+/source/', base.path_scope[0]
    ):
        scope = base.path_scope[0] + scope
    return ArtifactSourceRef(
        forge=base.forge,
        repository=base.repository,
        revision=base.revision,
        path_scope=(scope,),
    )


def _resolve_project_dependency_locks(
    project_dependencies: list[dict[str, Any]],
    release_repository: ReleaseRepository,
) -> tuple[dict[str, str], ...]:
    locks: list[dict[str, str]] = []
    for dependency in project_dependencies:
        ref = str(dependency.get("ref") or "").strip()
        _, _, project_id = ref.partition(":")
        version_spec = str(dependency.get("version") or "").strip()
        normalized_spec = normalize_version_spec(version_spec)
        try:
            versions = release_repository._release_digests_by_version(project_id)
        except Exception as exc:
            raise ProjectReleaseBuildError(
                f"cannot resolve Project dependency lock for {ref}: {exc}"
            ) from exc
        candidates: list[tuple[Version, str, str]] = []
        for version, digest in versions.items():
            try:
                parsed = Version(version)
            except InvalidVersion:
                continue
            if normalized_spec and parsed not in SpecifierSet(normalized_spec):
                continue
            candidates.append((parsed, version, digest))
        if not candidates:
            raise ProjectReleaseBuildError(
                f"no local release satisfies Project dependency {ref} {version_spec or '*'}"
            )
        _parsed, _version, digest = sorted(candidates, key=lambda item: item[0])[-1]
        locks.append(
            {
                "project_ref": ref,
                "version_spec": version_spec,
                "release_digest": digest,
            }
        )
    return tuple(sorted(locks, key=lambda item: item["project_ref"]))


def project_source_snapshot(
    *,
    project_dir: Path,
    workspace_root: Path,
    accept_compiler_outputs: bool = False,
) -> dict[str, Any]:
    """Identify the exact mutable Project source closure before release build."""
    from adaos.sdk.developer.compositions import normalized_definition

    workspace = Path(workspace_root).expanduser().resolve()
    project_root = Path(project_dir).expanduser().resolve()
    if workspace not in project_root.parents or not project_root.is_dir():
        raise ProjectReleaseBuildError(
            "Project source must be inside the selected Workspace"
        )
    definition = normalized_definition(_read_yaml(project_root / "project.yaml"))
    owned_refs = tuple(
        str(item["ref"]) for item in definition["components"]["owned"]
    )
    components: dict[str, dict[str, Any]] = {}
    for ref in owned_refs:
        root = _component_root(workspace, ref)
        snapshot = artifact_source_snapshot(
            root,
            accept_compiler_outputs=accept_compiler_outputs,
        )
        components[ref] = {
            "ref": ref,
            "path": root.relative_to(workspace).as_posix() + "/",
            "digest": snapshot["digest"],
            "file_count": snapshot["file_count"],
            "size_bytes": snapshot["size_bytes"],
        }

    project_snapshot = artifact_source_snapshot(project_root)
    identity = {
        "schema": "adaos.artifact.project_source_snapshot.v1",
        "project_id": definition["id"],
        "project_definition": definition,
        "project_source_digest": project_snapshot["digest"],
        "components": [components[key] for key in sorted(components)],
    }
    return {
        **identity,
        "source_revision": canonical_payload_digest(identity),
        "file_count": int(project_snapshot["file_count"])
        + sum(int(item["file_count"]) for item in components.values()),
        "size_bytes": int(project_snapshot["size_bytes"])
        + sum(int(item["size_bytes"]) for item in components.values()),
    }


def _retained_pinned_dependencies(
    requirement: DependencyRequirement,
    *,
    project_id: str,
    project_version: str,
    owned_refs: frozenset[str],
    package_store: ContentAddressedPackageStore,
    release_repository: ReleaseRepository,
) -> tuple[dict[str, ArtifactPackageRef], dict[str, tuple[DependencyRequirement, ...]]] | None:
    """Reuse an exact pin from this Project's verified prior release closure.

    A shared component can be upgraded globally while an isolated application
    still pins its previous immutable delivery. Its mutable source is no longer
    the source of that pin. Preserve the delivery and its transitive bindings;
    newly built components still undergo all current compiler checks.
    """
    specifiers = tuple(SpecifierSet(requirement.version_spec))
    if len(specifiers) != 1 or specifiers[0].operator != "==" or "*" in specifiers[0].version:
        return None
    versions = release_repository.release_digests_by_version(project_id)
    for version in sorted(versions, key=Version, reverse=True):
        if Version(version) >= Version(project_version):
            continue
        plan = release_repository.get_release(project_id, versions[version])
        packages = {item.key: item for item in plan.packages}
        pinned = packages.get(requirement.key)
        if pinned is None or Version(pinned.version) not in SpecifierSet(requirement.version_spec):
            continue
        children: dict[str, list[str]] = {}
        for binding in plan.bindings:
            children.setdefault(binding.consumer, []).append(binding.dependency)
        retained: dict[str, ArtifactPackageRef] = {}
        requirements: dict[str, tuple[DependencyRequirement, ...]] = {}
        pending = [pinned.key]
        while pending:
            ref = pending.pop()
            if ref in retained or ref in owned_refs:
                continue
            package = packages[ref]
            # The package store verifies archive content and manifest identity.
            # Never rebuild a missing/corrupt historical pin from mutable bytes.
            if not package_store.has(package.digest):
                raise ProjectReleaseBuildError(f"retained pinned dependency is unavailable: {ref} {package.digest}")
            verified = package_store.verify(package.digest)
            if verified.ref != package:
                raise ProjectReleaseBuildError(f"retained pinned dependency identity differs: {ref}")
            retained[ref] = package
            dependencies = tuple(packages[key] for key in children.get(ref, ()))
            requirements[package.digest] = tuple(DependencyRequirement(
                kind=item.kind, artifact_id=item.artifact_id, version_spec=f"=={item.version}"
            ) for item in dependencies)
            pending.extend(item.key for item in dependencies)
        return retained, requirements
    return None


def _checkpoint_usage_evidence(*, project_id: str, version: str, source_ref: ArtifactSourceRef,
                               evidence: tuple[Mapping[str, Any], ...], packages: tuple[BuiltArtifactPackage, ...],
                               repository: ReleaseRepository) -> tuple[Mapping[str, Any], ...]:
    """Keep the original build's contract usage when replaying its confirmed source.

    The producer contract catalog belongs to the build environment. Current
    source tests and Trial admission still run against the current Core.
    """
    from adaos.services.contract_evolution.records import validate
    from adaos.services.contract_evolution.service import USAGE
    from adaos.services.contract_evolution.usage import package_usage_evidence

    for item in evidence:
        custody = item.get("source_custody")
        if (not isinstance(custody, Mapping) or item.get("status") != "passed"
                or not custody.get("operation_id") or not custody.get("snapshot_digest")
                or custody["snapshot_digest"] != item.get("source_snapshot_digest")
                or custody.get("commit") != source_ref.revision or custody.get("repository") != source_ref.repository):
            continue
        previous = repository.release_digests_by_version(project_id).get(version)
        if previous:
            release = repository.get_release(project_id, previous).release
            qualification = tuple(row for row in release.validation_evidence if row.get("schema") != USAGE)
            historical = tuple(row for row in release.validation_evidence if row.get("schema") == USAGE)
            subjects = {(row.get("consumer_ref"), row.get("consumer_digest")) for row in historical}
            if (release.source_ref == source_ref and qualification == evidence and len(historical) == len(packages)
                    and subjects == {(package.ref.key, package.ref.digest) for package in packages}
                    and all(row.get("application_ref") == "project:" + project_id for row in historical)):
                return tuple(validate(row) for row in historical)
        break
    return package_usage_evidence(packages, project_id=project_id)


@_source_admission
def build_workspace_project_release(
    *,
    project_dir: Path,
    workspace_root: Path,
    source_ref: ArtifactSourceRef,
    package_store: ContentAddressedPackageStore,
    release_repository: ReleaseRepository,
    validation_evidence: tuple[Mapping[str, Any], ...] = (),
    active_workspace_lock: WorkspaceLock | None = None,
) -> ProjectReleaseBuildResult:
    from adaos.sdk.developer.compositions import normalized_definition
    workspace = Path(workspace_root).expanduser().resolve()
    project_root = Path(project_dir).expanduser().resolve()
    if workspace not in project_root.parents or not project_root.is_dir():
        raise ProjectReleaseBuildError(
            "Project source must be inside the selected Workspace"
        )
    definition = normalized_definition(_read_yaml(project_root / "project.yaml"))
    project_id = str(definition["id"])

    project_dependencies = [
        item
        for item in definition["components"]["dependencies"]
        if str(item.get("ref") or "").startswith("project:")
    ]
    component_dependencies: dict[str, DependencyRequirement] = {}
    for item in definition["components"]["dependencies"]:
        ref = str(item.get("ref") or "")
        if not ref.startswith(("skill:", "scenario:")):
            continue
        kind, artifact_id = _component_ref(ref)
        component_dependencies[ref] = DependencyRequirement(
            kind=kind,  # type: ignore[arg-type]
            artifact_id=artifact_id,
            version_spec=str(item.get("version") or ""),
        )
    project_dependency_locks = _resolve_project_dependency_locks(
        project_dependencies,
        release_repository,
    )

    owned_refs = tuple(
        str(item["ref"]) for item in definition["components"]["owned"]
    )
    owned_ref_set = frozenset(owned_refs)
    active_packages = {
        package.key: package
        for package in (
            active_workspace_lock.components if active_workspace_lock is not None else ()
        )
    }
    active_bindings_by_consumer: dict[str, list[str]] = {}
    for binding in (
        active_workspace_lock.bindings if active_workspace_lock is not None else ()
    ):
        active_bindings_by_consumer.setdefault(binding.consumer, []).append(
            binding.dependency
        )
    pending: list[tuple[str, bool]] = [(item, False) for item in owned_refs]
    pending.extend((ref, False) for ref in component_dependencies)

    built_by_ref: dict[str, BuiltArtifactPackage] = {}
    external_by_ref: dict[str, ArtifactPackageRef] = {}
    requirements_by_digest: dict[str, tuple[DependencyRequirement, ...]] = {}
    # Admit retained closures before traversal so a transitive pin cannot be
    # replaced by an unrelated global installation just because it is visited first.
    for ref, requirement in component_dependencies.items():
        active = active_packages.get(ref)
        if active is not None and Version(active.version) in SpecifierSet(requirement.version_spec):
            continue
        retained = _retained_pinned_dependencies(
            requirement,
            project_id=project_id,
            project_version=str(definition["version"]),
            owned_refs=owned_ref_set,
            package_store=package_store,
            release_repository=release_repository,
        )
        if retained is None:
            continue
        retained_packages, retained_requirements = retained
        for key, package in retained_packages.items():
            declaration = component_dependencies.get(key)
            if declaration is not None and Version(package.version) not in SpecifierSet(declaration.version_spec):
                raise ProjectReleaseBuildError(f"retained dependency conflicts with declared version for {key}")
            existing = external_by_ref.get(key)
            if existing is not None and existing.digest != package.digest:
                raise ProjectReleaseBuildError(f"retained dependency closures conflict for {key}")
            external_by_ref[key] = package
        requirements_by_digest.update(retained_requirements)
    while pending:
        ref, optional = pending.pop(0)
        if ref in built_by_ref or ref in external_by_ref:
            continue
        active_package = active_packages.get(ref)
        declared_requirement = component_dependencies.get(ref)
        active_matches_declaration = (
            (
                declared_requirement is None
                or not declared_requirement.version_spec
                or Version(active_package.version)
                in SpecifierSet(declared_requirement.version_spec)
            )
            if active_package is not None
            else False
        )
        if (
            ref not in owned_ref_set
            and active_package is not None
            and active_matches_declaration
        ):
            external_by_ref[ref] = active_package
            requirements = tuple(
                DependencyRequirement(
                    kind=dependency.kind,
                    artifact_id=dependency.artifact_id,
                    version_spec=f"=={dependency.version}",
                )
                for dependency_ref in active_bindings_by_consumer.get(ref, ())
                if (dependency := active_packages.get(dependency_ref)) is not None
            )
            requirements_by_digest[active_package.digest] = requirements
            pending.extend((item.key, item.optional) for item in requirements)
            continue
        try:
            root = _component_root(workspace, ref)
        except ProjectReleaseBuildError:
            if optional:
                continue
            raise
        kind, artifact_id = _component_ref(ref)
        relative = root.relative_to(workspace).as_posix() + "/"
        built = build_artifact_package(
            root,
            kind=kind,  # type: ignore[arg-type]
            source_ref=_source_ref(source_ref, relative),
        )
        if built.ref.artifact_id != artifact_id:
            raise ProjectReleaseBuildError(
                f"component identity differs from Project ref: {ref}"
            )
        _validate_activation_assessment(built)
        if ref in owned_ref_set:
            _validate_application_tool_permissions(built, definition.get("permission_profile"))
        built_by_ref[ref] = built
        manifest_name = _component_manifest_name(kind)
        requirements = parse_artifact_requirements(
            _read_yaml(root / manifest_name), kind=kind  # type: ignore[arg-type]
        )
        requirements_by_digest[built.ref.digest] = requirements
        pending.extend((item.key, item.optional) for item in requirements)

    primary_ref = next(
        (
            str(item["ref"])
            for item in definition["components"]["owned"]
            if item.get("role") == "primary"
        ),
        "",
    )
    if not primary_ref:
        raise ProjectReleaseBuildError(
            "Project release requires one primary owned component"
        )
    primary = built_by_ref[primary_ref]
    declared_requirements = list(
        requirements_by_digest.get(primary.ref.digest, ())
    )
    declared_requirements.extend(component_dependencies.values())
    requirements_by_digest[primary.ref.digest] = tuple(declared_requirements)

    catalog = PackageCatalog(
        [
            *(item.ref for item in built_by_ref.values()),
            *external_by_ref.values(),
        ]
    )
    owned = tuple(built_by_ref[ref].ref for ref in owned_refs)
    project_source = _source_ref(source_ref, project_root.relative_to(workspace).as_posix() + "/")
    contract_usage = _checkpoint_usage_evidence(
        project_id=project_id, version=str(definition["version"]), source_ref=project_source,
        evidence=validation_evidence, packages=tuple(built_by_ref[ref] for ref in owned_refs),
        repository=release_repository,
    )
    plan = build_project_release(
        project_id=project_id,
        source_branch=release_repository.source_branch,
        version=str(definition["version"]),
        source_ref=project_source,
        components=owned,
        catalog=catalog,
        requirements_by_package=requirements_by_digest,
        validation_evidence=(*validation_evidence, *contract_usage),
        project_definition=definition,
        project_dependency_locks=project_dependency_locks,
    )
    release_digest = plan.release.release_digest or plan.release.computed_digest()
    if not release_repository.release_path(project_id, release_digest).is_file():
        archives = {item.ref.digest: item.archive_bytes for item in built_by_ref.values()}
        validate_project_webui_inputs(plan, lambda digest: archives[digest] if digest in archives else package_store.read(digest))
    selected = {item.digest for item in plan.packages}
    package_paths: list[Path] = []
    for built in sorted(built_by_ref.values(), key=lambda item: item.ref.key):
        if built.ref.digest not in selected:
            continue
        package_store.put(built.archive_bytes, expected_digest=built.ref.digest)
        package_paths.append(package_store.package_path(built.ref.digest))
    release_path = release_repository.put_release(plan)
    return ProjectReleaseBuildResult(
        plan=plan,
        release_path=release_path,
        package_paths=tuple(package_paths),
    )


__all__ = [
    "DEV_PROJECT_RELEASE_BUILDER",
    "ProjectReleaseBuildError",
    "ProjectReleaseBuildResult",
    "build_workspace_project_release",
    "project_release_build_evidence",
    "project_source_snapshot",
    "validate_project_webui_inputs",
    "review_project_composition",
]
