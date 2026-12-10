"""Build exact, local-only Builder project package closures for adoption tests.

The explicitly selected Project source is exported from two retained registry
commits. Do not modify, fetch, publish, or activate either registry checkout.
The resulting normal ProjectRelease/PackageStore records are inputs to the
isolated runtime witness, not public channel or Trial acceptance records.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from adaos.domain.artifact_release import ArtifactSourceRef, canonical_payload_digest
from adaos.services.artifact_pipeline.channels import ReleaseRepository
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, _canonical_package_bytes
from adaos.services.artifact_pipeline.project_build import build_workspace_project_release
from adaos.services.artifact_pipeline.releases import parse_artifact_requirements
from adaos.services.ui_capabilities import validate_webui_capabilities

PROJECT = "adaos_builder"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def read_manifest(repo: Path, revision: str, path: str) -> dict:
    value = yaml.safe_load(git(repo, "show", f"{revision}:{path}"))
    if not isinstance(value, dict):
        raise ValueError(f"Not a manifest: {path}")
    return value


def selected_source_scopes(repo: Path, revision: str) -> tuple[list[str], dict]:
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or git(repo, "rev-parse", revision).decode().strip() != revision:
        raise ValueError("An exact retained registry commit is required")
    project_path = f"projects/{PROJECT}"
    project = read_manifest(repo, revision, project_path + "/project.yaml")
    if project["id"] != PROJECT:
        raise ValueError("Unexpected Project identity")
    scopes = {project_path}
    pending = [(row["ref"], False) for row in project["components"]["owned"]]
    pending.extend((row["ref"], False) for row in project["components"]["dependencies"])
    considered = set()
    while pending:
        ref, optional = pending.pop(0)
        if ref in considered:
            continue
        considered.add(ref)
        kind, _, identity = ref.partition(":")
        if kind not in {"scenario", "skill"} or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", identity):
            raise ValueError(f"Unresolved Project dependency: {ref}")
        folder = f"{kind}s/{identity}"
        try:
            manifest = read_manifest(repo, revision, f"{folder}/{kind}.yaml")
        except subprocess.CalledProcessError:
            if optional:
                continue
            raise
        scopes.add(folder)
        pending.extend((row.key, row.optional) for row in parse_artifact_requirements(manifest, kind=kind))
    return sorted(scopes), project


def export_exact_source(repo: Path, revision: str, target: Path, scopes: list[str]) -> None:
    target.mkdir(parents=True, exist_ok=False)
    archive = git(repo, "archive", "--format=zip", revision, "--", *scopes)
    with ZipFile(io.BytesIO(archive)) as bundle:
        for info in bundle.infolist():
            path = (target / info.filename).resolve()
            if not path.is_relative_to(target.resolve()):
                raise ValueError("Registry archive contains an escaping path")
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                if not any(info.filename.startswith(scope + "/") for scope in scopes):
                    raise ValueError("Registry archive contains an unselected file")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bundle.read(info))


def qualify(repo: Path, revision: str, target: Path, store, releases) -> dict:
    scopes, project = selected_source_scopes(repo, revision)
    export_exact_source(repo, revision, target, scopes)
    webui = json.loads((target / "scenarios/builder/webui.json").read_text(encoding="utf-8"))
    admitted = validate_webui_capabilities(webui)
    if not admitted["ok"]:
        raise ValueError(f"Builder WebUI admission failed: {admitted['findings']}")
    source = ArtifactSourceRef(forge="local", repository="selected-registry-commit",
                              revision=revision, path_scope=tuple(scope + "/" for scope in scopes))
    result = build_workspace_project_release(project_dir=target / "projects" / PROJECT,
        workspace_root=target, source_ref=source, package_store=store, release_repository=releases,
        validation_evidence=({"status":"passed", "scope":"local exact Builder WebUI capability admission",
                              "webui_digest": canonical_payload_digest(webui)},))
    # The store, the release repository and every packaged byte independently
    # retain the exact source identity. This is not a health/activation claim.
    for package in result.plan.packages:
        archive, verified = store.read_verified(package.digest)
        if verified.ref != package or package.source_ref.revision != revision:
            raise ValueError("The package closure changed the selected source")
        materialized = target / package.materialization_path
        with ZipFile(io.BytesIO(archive)) as bundle:
            for name in verified.file_names:
                if _canonical_package_bytes((materialized / name).read_bytes()) != bundle.read(name):
                    raise ValueError(f"Packaged source differs: {package.key}:{name}")
    retained = releases.get_release(PROJECT, result.plan.release.release_digest)
    if retained.explain() != result.plan.explain():
        raise ValueError("Retained ProjectRelease plan differs")
    return {"registry_revision":revision,"project_version":project["version"],"source_scopes":scopes,
            "release_digest":retained.release.release_digest,"packages":[row.to_dict() for row in retained.packages],
            "webui_digest":canonical_payload_digest(webui),"status":"verified"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry-root", required=True, type=Path)
    parser.add_argument("--previous", required=True)
    parser.add_argument("--current", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.is_relative_to(args.registry_root.resolve()) or output.exists():
        parser.error("Use a new isolated output directory outside the selected registry checkout")
    output.mkdir(parents=True)
    store = ContentAddressedPackageStore(output / "packages")
    releases = ReleaseRepository(output / "releases", source_branch="dev2027")
    previous = qualify(args.registry_root, args.previous, output / "previous-source", store, releases)
    current = qualify(args.registry_root, args.current, output / "current-source", store, releases)
    if previous["release_digest"] == current["release_digest"] or previous["project_version"] == current["project_version"]:
        raise ValueError("The new package must identify a separate development version")
    result = {"schema":"adaos.e2e.builder_workbench_packages.v1","scope":"selected exact local Project release closure; not publication or active runtime",
              "previous":previous,"current":current,"model_calls":0,"publication_effects":0}
    (output / "receipt.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"project":PROJECT,"previous":previous["release_digest"],"current":current["release_digest"],
                      "packages":len(current["packages"]),"status":"verified"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
