from __future__ import annotations

import io
import json
import os
import stat
import zipfile
from pathlib import Path

import pytest
import yaml

from adaos.domain.artifact_release import (
    ArtifactSourceRef,
    ProjectRelease,
    WorkspaceLock,
    canonical_json_bytes,
    sha256_digest,
)
from adaos.services.artifact_pipeline import (
    ContentAddressedPackageStore,
    PackageBuildError,
    PackageVerificationError,
    build_artifact_package,
    verify_artifact_package,
)
from adaos.services.artifact_pipeline.packages import (
    package_manifests_content_equivalent,
)
from adaos.services.builder.governed import builder_change_definition


def _source() -> ArtifactSourceRef:
    return ArtifactSourceRef(
        forge="github",
        repository="inimatic/adaos-registry",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("scenarios/recipes/",),
    )


def test_explicit_quarantine_recovery_preserves_exact_archive(tmp_path):
    built = build_artifact_package(_scenario(tmp_path / 'source'), kind='scenario', source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / 'packages')
    store.put(built.archive_bytes)
    retained = store.quarantine(built.ref.digest, reason='verification-failed')
    assert not store.has(built.ref.digest)
    assert store.restore_quarantined(built.ref.digest).ref == built.ref
    assert store.read(built.ref.digest) == built.archive_bytes
    assert retained.is_file()


def test_explicit_quarantine_recovery_refuses_digest_mismatch(tmp_path):
    built = build_artifact_package(_scenario(tmp_path / 'source'), kind='scenario', source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / 'packages')
    store.put(built.archive_bytes)
    retained = store.quarantine(built.ref.digest, reason='verification-failed')
    retained.write_bytes(b'corrupt')
    with pytest.raises(PackageVerificationError):
        store.restore_quarantined(built.ref.digest)
    assert not store.has(built.ref.digest)


def test_explicit_quarantine_recovery_still_rejects_secrets(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline import packages
    original = packages.assert_release_bytes_secret_free
    monkeypatch.setattr(packages, 'assert_release_bytes_secret_free', lambda *args: None)
    source = _scenario(tmp_path / 'source')
    (source / 'credentials.txt').write_text('api_key=AbCd0123456789-secret-value', encoding='utf8')
    built = build_artifact_package(source, kind='scenario', source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / 'packages')
    store.put(built.archive_bytes)
    store.quarantine(built.ref.digest, reason='verification-failed')
    monkeypatch.setattr(packages, 'assert_release_bytes_secret_free', original)
    with pytest.raises(PackageVerificationError, match='secret-like material'):
        store.restore_quarantined(built.ref.digest)
    assert not store.has(built.ref.digest)


def test_safe_parser_acceleration_preserves_exact_package_bytes(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline import packages

    root = _scenario(tmp_path)
    fast = build_artifact_package(root, kind="scenario", source_ref=_source())
    monkeypatch.setattr(packages, "load_safe_yaml", yaml.safe_load)
    fallback = build_artifact_package(root, kind="scenario", source_ref=_source())
    assert fast.ref == fallback.ref
    assert fast.archive_bytes == fallback.archive_bytes
    assert verify_artifact_package(fast.archive_bytes).ref == fast.ref


@pytest.mark.parametrize("extra", ["broken: [unterminated\n",
    "injected: !!python/object/apply:builtins.str [must-not-run]\n"])
def test_accelerated_package_manifest_parser_still_validates_full_safe_document(tmp_path, extra):
    root = _scenario(tmp_path)
    (root / "scenario.yaml").write_text("id: recipes\nversion: 1.2.3\n" + extra, encoding="utf-8")
    with pytest.raises(PackageBuildError, match="cannot parse scenario.yaml"):
        build_artifact_package(root, kind="scenario", source_ref=_source())


def test_package_content_equivalence_allows_only_build_policy_change() -> None:
    expected = {
        "schema": "adaos.artifact.component_package.v1",
        "artifact_id": "example_skill",
        "version": "1.0.0",
        "build_policy_digest": "sha256:" + "1" * 64,
        "files": [
            {
                "path": "skill.yaml",
                "size": 10,
                "digest": "sha256:" + "2" * 64,
            }
        ],
    }
    rebuilt = json.loads(json.dumps(expected))
    rebuilt["build_policy_digest"] = "sha256:" + "3" * 64

    assert package_manifests_content_equivalent(expected, rebuilt) is True

    rebuilt["files"][0]["digest"] = "sha256:" + "4" * 64
    assert package_manifests_content_equivalent(expected, rebuilt) is False


def _scenario(root: Path) -> Path:
    scenario = root / "recipes"
    (scenario / "assets").mkdir(parents=True)
    (scenario / "artifacts" / "part0").mkdir(parents=True)
    (scenario / "__pycache__").mkdir()
    (scenario / "scenario.yaml").write_text(
        "id: recipes\nversion: 1.2.3\ntitle: Recipes\n",
        encoding="utf-8",
    )
    (scenario / "webui.json").write_text('{"ui": {}}\n', encoding="utf-8")
    (scenario / "assets" / "icon.svg").write_text("<svg/>\n", encoding="utf-8")
    (scenario / "artifacts" / "part0" / "private-source.md").write_text(
        "private research intake\n", encoding="utf-8"
    )
    (scenario / "builder.draft.json").write_text(
        '{"private": true}\n', encoding="utf-8"
    )
    (scenario / "prompt_state.json").write_text(
        '{"workflow": "prototype"}\n', encoding="utf-8"
    )
    (scenario / "builder_memory.md").write_text("private notes\n", encoding="utf-8")
    (scenario / "tests").mkdir()
    (scenario / "tests" / "test_contract.py").write_text(
        "assert True\n", encoding="utf-8"
    )
    (scenario / "ui_revisions").mkdir()
    (scenario / "ui_revisions" / "001.json").write_text("{}\n", encoding="utf-8")
    (scenario / "__pycache__" / "generated.pyc").write_bytes(b"cache")
    return scenario


def _add_empty_conversational_package(scenario: Path) -> None:
    manifest_path = scenario / "scenario.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["conversational"] = {"manifest": "conversational/manifest.yaml"}
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    package = scenario / "conversational"
    package.mkdir()
    sources = {
        "manifest.yaml": {
            "schema": "adaos.conversational.package_manifest.v1",
            "package_id": "recipes",
            "package_kind": "scenario",
            "owner_ref": {"kind": "scenario", "id": "recipes"},
            "version": "1.2.3",
            "workflow_refs": [],
            "default_locale": "en",
            "files": {
                "input": "input.yaml",
                "entities": "entities.yaml",
                "examples": "examples.yaml",
                "affordances": "affordances.yaml",
                "repair": "repair.yaml",
                "output": "output.yaml",
                "stories": [],
                "locales": ["locale.en.yaml"],
            },
            "locales": ["en"],
            "privacy_defaults": {
                "source_scope": "scenario",
                "runtime_overlay_scope": "user",
                "public_promotion": "requires_review",
            },
            "compiled_outputs": [],
            "compatibility_aliases": [],
        },
        "input.yaml": {
            "schema": "adaos.conversational.input.v1",
            "package_id": "recipes",
            "intents": [],
            "policy": {
                "default_confidence": 0.8,
                "abstain_below": 0.5,
                "protected_action_confirmation": True,
            },
        },
        "entities.yaml": {
            "schema": "adaos.conversational.entities.v1",
            "package_id": "recipes",
            "entities": [],
        },
        "examples.yaml": {
            "schema": "adaos.conversational.examples.v1",
            "package_id": "recipes",
            "examples": [],
            "hard_negatives": [],
        },
        "affordances.yaml": {
            "schema": "adaos.conversational.affordances.v1",
            "package_id": "recipes",
            "affordances": [],
        },
        "repair.yaml": {
            "schema": "adaos.conversational.repair.v1",
            "package_id": "recipes",
            "policies": [],
        },
        "output.yaml": {
            "schema": "adaos.conversational.output.v1",
            "package_id": "recipes",
            "outputs": [],
        },
        "locale.en.yaml": {
            "schema": "adaos.conversational.locale.v1",
            "package_id": "recipes",
            "locale": "en",
            "messages": {},
        },
    }
    for name, value in sources.items():
        (package / name).write_text(
            yaml.safe_dump(value, sort_keys=False),
            encoding="utf-8",
        )


def test_package_build_is_deterministic_and_excludes_dev_state(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path)
    (scenario / ".gitignore").write_text(
        ".skill_env.json\n__pycache__/\n", encoding="utf-8"
    )
    (scenario / ".skill_state").mkdir()
    (scenario / ".skill_state" / "runtime.json").write_text(
        '{"local": true}\n', encoding="utf-8"
    )
    (scenario / "ml" / "weights").mkdir(parents=True)
    (scenario / "ml" / "weights" / "model.pt").write_bytes(b"model-weights")

    first = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    os.utime(scenario / "scenario.yaml", (1_900_000_000, 1_900_000_000))
    second = build_artifact_package(scenario, kind="scenario", source_ref=_source())

    assert first.archive_bytes == second.archive_bytes
    assert first.ref.digest == second.ref.digest
    verified = verify_artifact_package(
        first.archive_bytes, expected_digest=first.ref.digest
    )
    assert verified.ref == first.ref
    assert "scenario.yaml" in verified.file_names
    assert "builder.draft.json" not in verified.file_names
    assert "prompt_state.json" not in verified.file_names
    assert "builder_memory.md" not in verified.file_names
    assert ".gitignore" not in verified.file_names
    assert not any(item.startswith("artifacts/") for item in verified.file_names)
    assert not any(item.startswith("ml/weights/") for item in verified.file_names)
    assert not any(item.startswith("tests/") for item in verified.file_names)
    assert not any(item.startswith("ui_revisions/") for item in verified.file_names)
    assert not any("__pycache__" in item for item in verified.file_names)
    assert not any(".skill_state" in item for item in verified.file_names)


def test_package_build_normalizes_text_line_endings_across_checkouts(
    tmp_path: Path,
) -> None:
    lf = _scenario(tmp_path / "lf")
    crlf = _scenario(tmp_path / "crlf")
    for lf_path in lf.rglob("*"):
        if not lf_path.is_file():
            continue
        relative = lf_path.relative_to(lf)
        crlf_path = crlf / relative
        data = lf_path.read_bytes()
        if b"\0" in data:
            continue
        canonical = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        lf_path.write_bytes(canonical)
        crlf_path.write_bytes(canonical.replace(b"\n", b"\r\n"))

    lf_package = build_artifact_package(lf, kind="scenario", source_ref=_source())
    crlf_package = build_artifact_package(crlf, kind="scenario", source_ref=_source())

    assert lf_package.archive_bytes == crlf_package.archive_bytes
    assert lf_package.ref.digest == crlf_package.ref.digest


def test_package_build_preserves_binary_line_ending_bytes(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path)
    binary = b"\xffbinary\r\ncontent\r"
    (scenario / "assets" / "sample.bin").write_bytes(binary)

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())

    with zipfile.ZipFile(io.BytesIO(built.archive_bytes), mode="r") as archive:
        assert archive.read("assets/sample.bin") == binary


def test_package_digest_changes_with_content(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path)
    first = build_artifact_package(scenario, kind="scenario", source_ref=_source())

    (scenario / "webui.json").write_text(
        '{"ui": {"favorites": true}}\n', encoding="utf-8"
    )
    second = build_artifact_package(scenario, kind="scenario", source_ref=_source())

    assert first.ref.digest != second.ref.digest
    assert first.ref.manifest_digest != second.ref.manifest_digest


def test_package_persists_builder_target_and_packaged_schema_identity(
    tmp_path: Path,
) -> None:
    scenario = _scenario(tmp_path)
    schema = scenario / "recipes.schema.json"
    schema.write_text('{"type":"object"}\n', encoding="utf-8")

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes)

    assert built.ref.builder_id == "adaos.package_builder.v1"
    assert built.ref.build_policy_digest.startswith("sha256:")
    assert built.ref.materialization_path == "scenarios/recipes"
    assert [item.lock_id for item in built.ref.schema_locks] == [
        "scenario:recipes:recipes.schema.json"
    ]
    assert verified.ref == built.ref
    assert verified.package_manifest["schema_locks"] == [
        built.ref.schema_locks[0].to_dict()
    ]


def test_package_locks_and_revalidates_conversational_sources(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path)
    _add_empty_conversational_package(scenario)

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes)

    assert built.ref.conversational_lock is not None
    assert (
        built.ref.conversational_lock.lock_id == "conversational:scenario:recipes@1.2.3"
    )
    assert built.package_manifest["conversational_lock"] == (
        built.ref.conversational_lock.to_dict()
    )
    assert verified.ref == built.ref


def test_package_includes_manifest_bound_conversational_stories(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path)
    _add_empty_conversational_package(scenario)
    package = scenario / "conversational"
    manifest_path = package / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["stories"] = ["tests/stories/no-match.yaml"]
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    repair_path = package / "repair.yaml"
    repair = yaml.safe_load(repair_path.read_text(encoding="utf-8"))
    repair["policies"] = [
        {
            "id": "no_match",
            "kind": "no_match",
            "max_attempts": 2,
            "output_ref": "repair_no_match",
            "terminal_outcome": "clarification",
        }
    ]
    repair_path.write_text(yaml.safe_dump(repair, sort_keys=False), encoding="utf-8")
    output_path = package / "output.yaml"
    output = yaml.safe_load(output_path.read_text(encoding="utf-8"))
    output["outputs"] = [
        {
            "id": "repair_no_match",
            "kind": "repair",
            "audience": "user",
            "risk_level": "none",
            "reason_code": "no_match",
            "explanation": "The request did not match.",
            "summary": "Please rephrase the request.",
            "content_parts": [],
            "details": [],
            "actions": [],
            "next_expected_input": "text",
            "handoff_target": None,
        }
    ]
    output_path.write_text(yaml.safe_dump(output, sort_keys=False), encoding="utf-8")
    story = {
        "schema": "adaos.conversational.story.v1",
        "id": "recipes.no_match.en",
        "story_kind": "dialog",
        "workflow_type": None,
        "locale": "en",
        "channel": "text",
        "actor": {"id": "user:local", "permissions": [], "roles": []},
        "start": None,
        "steps": [
            {
                "user": "Show the weather",
                "given": {
                    "proposal": {
                        "kind": "unrelated",
                        "intent_id": None,
                        "command": None,
                        "skill_id": None,
                        "operation_id": None,
                        "arguments": {},
                        "confidence": 0.99,
                        "action_policy": {
                            "schema": "adaos.conversation.action_policy.v1",
                            "risk_class": "read",
                            "side_effect": "none",
                            "confirmation": "none",
                        },
                    },
                    "event": None,
                    "skill_result": None,
                    "output_ref": "repair_no_match",
                },
                "expect": {
                    "proposal": {
                        "kind": "unrelated",
                        "command": None,
                        "confidence_at_least": 0.99,
                    },
                    "command": None,
                    "transition_id": None,
                    "state": None,
                    "reason_code": None,
                    "output": {
                        "kind": "repair",
                        "output_ref": "repair_no_match",
                        "summary": "Please rephrase the request.",
                        "actions": [],
                        "next_expected_input": "text",
                    },
                    "repair": {
                        "reason_code": "no_match",
                        "next_expected_input": "text",
                    },
                },
            }
        ],
    }
    story_path = package / "tests" / "stories" / "no-match.yaml"
    story_path.parent.mkdir(parents=True)
    story_path.write_text(yaml.safe_dump(story, sort_keys=False), encoding="utf-8")

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes)

    assert "conversational/tests/stories/no-match.yaml" in verified.file_names
    assert "tests/test_contract.py" not in verified.file_names


def test_package_release_reference_locks_exact_governed_workflow(
    tmp_path: Path,
) -> None:
    scenario = _scenario(tmp_path)
    (scenario / "scenario.yaml").write_text(
        "id: recipes\nversion: 1.2.3\nworkflow:\n  manifest: workflow.json\n",
        encoding="utf-8",
    )
    (scenario / "workflow.json").write_text(
        json.dumps(builder_change_definition(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes)

    assert built.ref.workflow_lock is not None
    assert built.ref.workflow_lock.lock_id == (
        f"workflow:builder.change@{builder_change_definition()['definition_version']}"
    )
    assert built.ref.workflow_validation_lock is not None
    assert built.ref.workflow_binding_digest is not None
    assert built.ref.workflow_role_policy_digest is not None
    assert {item.adapter_id for item in built.ref.workflow_adapter_locks} == {
        "always",
        "builder.codex.run",
        "builder.codex.run.compensate",
        "builder.prototype.derive",
        "builder.prototype.derive.compensate",
        "builder.trial.activate",
        "builder.publication.publish",
    }
    assert built.package_manifest["workflow_lock"] == built.ref.workflow_lock.to_dict()
    assert built.package_manifest["workflow_validation_lock"] == (
        built.ref.workflow_validation_lock.to_dict()
    )
    assert built.package_manifest["workflow_binding_digest"] == (
        built.ref.workflow_binding_digest
    )
    assert built.package_manifest["workflow_role_policy_digest"] == (
        built.ref.workflow_role_policy_digest
    )
    assert verified.ref == built.ref

    release = ProjectRelease(
        project_id="recipes",
        version="1.2.3",
        source_ref=_source(),
        components=(built.ref,),
    ).seal()
    restored_release = ProjectRelease.from_mapping(release.to_dict())
    assert restored_release.components[0].workflow_lock == built.ref.workflow_lock
    assert restored_release.components[0].workflow_binding_digest == (
        built.ref.workflow_binding_digest
    )

    workspace_lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-07-31T00:00:00+00:00",
        components=(built.ref,),
    )
    restored_lock = WorkspaceLock.from_mapping(workspace_lock.to_dict())
    assert restored_lock.components[0].workflow_lock == built.ref.workflow_lock
    assert restored_lock.components[0].workflow_adapter_locks == (
        built.ref.workflow_adapter_locks
    )


def test_package_release_can_checkpoint_unbound_governed_workflow(
    tmp_path: Path,
) -> None:
    scenario = _scenario(tmp_path)
    definition = builder_change_definition()
    definition["workflow_type"] = "research.pipeline"
    definition["aggregate_type"] = "research.pipeline"
    definition["definition_version"] = "0.1.0"
    definition["transitions"][0]["guards"][0]["id"] = "research.experimental_guard"
    (scenario / "scenario.yaml").write_text(
        "id: recipes\nversion: 1.2.3\nworkflow:\n  manifest: workflow.json\n",
        encoding="utf-8",
    )
    (scenario / "workflow.json").write_text(
        json.dumps(definition, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes)

    assert built.ref.workflow_lock is not None
    assert built.ref.workflow_lock.lock_id == "workflow:research.pipeline@0.1.0"
    assert built.ref.workflow_validation_lock is None
    assert built.ref.workflow_adapter_locks == ()
    assert built.ref.workflow_binding_digest is None
    assert built.ref.workflow_role_policy_digest is None
    assert built.package_manifest["workflow_lock"] == built.ref.workflow_lock.to_dict()
    assert "workflow_validation_lock" not in built.package_manifest
    assert "workflow_adapter_locks" not in built.package_manifest
    assert "workflow_binding_digest" not in built.package_manifest
    assert "workflow_role_policy_digest" not in built.package_manifest
    assert verified.ref == built.ref


def test_package_verifier_rejects_bound_workflow_without_exact_lock() -> None:
    definition = json.dumps(builder_change_definition()).encode("utf-8")
    archive = _package_archive_with_files(
        [
            (
                "scenario.yaml",
                b"id: recipes\nversion: 1.2.3\nworkflow:\n  manifest: workflow.json\n",
            ),
            ("workflow.json", definition),
        ]
    )

    with pytest.raises(PackageVerificationError, match="workflow_lock does not match"):
        verify_artifact_package(archive)


def test_package_accepts_zero_byte_files(tmp_path: Path) -> None:
    artifact = tmp_path / "empty-file-skill"
    artifact.mkdir()
    (artifact / "skill.yaml").write_text(
        "name: empty_file_skill\nversion: 1.0.0\n",
        encoding="utf-8",
    )
    (artifact / "config.json").write_bytes(b"")

    built = build_artifact_package(artifact, kind="skill", source_ref=_source())
    verified = verify_artifact_package(
        built.archive_bytes,
        expected_digest=built.ref.digest,
    )

    record = next(
        item
        for item in verified.package_manifest["files"]
        if item["path"] == "config.json"
    )
    assert record["size"] == 0


def test_package_verifier_rejects_traversal_and_symlink_entries() -> None:
    traversal = io.BytesIO()
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../escape.txt", b"no")
    with pytest.raises(PackageVerificationError, match="unsafe package path"):
        verify_artifact_package(traversal.getvalue())

    symlink = io.BytesIO()
    with zipfile.ZipFile(symlink, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "target")
    with pytest.raises(PackageVerificationError, match="symbolic link"):
        verify_artifact_package(symlink.getvalue())


def _package_archive_with_files(files: list[tuple[str, bytes]]) -> bytes:
    manifest = {
        "schema": "adaos.artifact.component_package.v1",
        "kind": "scenario",
        "artifact_id": "recipes",
        "version": "1.2.3",
        "source_ref": _source().to_dict(),
        "files": [
            {"path": name, "size": len(data), "digest": sha256_digest(data)}
            for name, data in files
        ],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files:
            archive.writestr(name, data)
        archive.writestr(".adaos/package-manifest.json", canonical_json_bytes(manifest))
    return buffer.getvalue()


@pytest.mark.parametrize(
    "name",
    [
        "assets/file:stream",
        "assets/CON",
        "assets/name.",
        "assets/name ",
    ],
)
def test_package_verifier_rejects_nonportable_paths(name: str) -> None:
    archive = _package_archive_with_files(
        [
            ("scenario.yaml", b"id: recipes\nversion: 1.2.3\n"),
            (name, b"unsafe"),
        ]
    )
    with pytest.raises(PackageVerificationError, match="package path"):
        verify_artifact_package(archive)


def test_package_verifier_rejects_casefold_collisions() -> None:
    archive = _package_archive_with_files(
        [
            ("scenario.yaml", b"id: recipes\nversion: 1.2.3\n"),
            ("assets/Icon.svg", b"one"),
            ("assets/icon.svg", b"two"),
        ]
    )
    with pytest.raises(PackageVerificationError, match="collide"):
        verify_artifact_package(archive)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        (".env", "TOKEN=secret\n"),
        ("assets/private.pem", "not-even-a-key\n"),
        ("config.txt", "-----BEGIN PRIVATE KEY-----\nsecret\n"),
        ("config.json", '{"cloudflare_api_token":"' + "cf" * 24 + '"}\n'),
        ("browser-state.json", '{"root_token":"mcp_' + "a" * 48 + '"}\n'),
    ],
)
def test_package_builder_rejects_secret_like_inputs(
    tmp_path: Path,
    name: str,
    content: str,
) -> None:
    scenario = _scenario(tmp_path)
    target = scenario / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    with pytest.raises(PackageBuildError, match="prohibited|private-key|secret-like"):
        build_artifact_package(scenario, kind="scenario", source_ref=_source())


def test_package_verifier_rejects_external_secret_like_inputs() -> None:
    archive = _package_archive_with_files(
        [
            ("scenario.yaml", b"id: recipes\nversion: 1.2.3\n"),
            (".env", b"TOKEN=secret\n"),
        ]
    )
    with pytest.raises(PackageVerificationError, match="prohibited"):
        verify_artifact_package(archive)


def test_content_addressed_store_verifies_and_materializes_atomically(
    tmp_path: Path,
) -> None:
    scenario = _scenario(tmp_path / "source")
    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / "packages")

    stored = store.put(built.archive_bytes, expected_digest=built.ref.digest)
    assert stored.ref == built.ref
    assert store.has(built.ref.digest)

    target = tmp_path / "workspace" / "scenarios" / "recipes"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old\n", encoding="utf-8")
    materialized = store.materialize(built.ref.digest, target)

    assert materialized.ref == built.ref
    assert not (target / "old.txt").exists()
    assert (target / "scenario.yaml").exists()
    assert not (target / ".adaos" / "package-manifest.json").exists()
    assert not list(target.parent.glob(".recipes.backup-*"))
    assert not list(target.parent.glob(".recipes.stage-*"))


def test_store_quarantines_corrupt_existing_package(tmp_path: Path) -> None:
    scenario = _scenario(tmp_path / "source")
    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / "packages")
    store.put(built.archive_bytes)
    package_path = store.package_path(built.ref.digest)
    package_path.write_bytes(b"corrupt")

    with pytest.raises(PackageVerificationError):
        store.read(built.ref.digest)

    assert not package_path.exists()
    assert list(
        (tmp_path / "packages" / "quarantine").glob("*.verification-failed.*.zip")
    )


def test_store_preserves_existing_package_on_transient_read_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _scenario(tmp_path / "source")
    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / "packages")
    store.put(built.archive_bytes)
    package_path = store.package_path(built.ref.digest)
    original_read_bytes = Path.read_bytes

    def transient_read_failure(path: Path) -> bytes:
        if path == package_path:
            raise PermissionError("simulated sharing violation")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", transient_read_failure)

    with pytest.raises(PermissionError, match="simulated sharing violation"):
        store.put(built.archive_bytes)

    assert package_path.exists()
    assert not (tmp_path / "packages" / "quarantine").exists()


def test_store_verify_and_extract_each_use_one_verification_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _scenario(tmp_path / "source")
    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / "packages")
    store.put(built.archive_bytes)

    import adaos.services.artifact_pipeline.packages as package_module

    original = package_module._verify_artifact_package
    calls: list[str | None] = []

    def counted(data, *, expected_digest=None, limits=None, extract_to=None, include_skill_tool_manifest=False):
        calls.append(expected_digest)
        return original(
            data,
            expected_digest=expected_digest,
            limits=limits,
            extract_to=extract_to,
            include_skill_tool_manifest=include_skill_tool_manifest,
        )

    monkeypatch.setattr(package_module, "_verify_artifact_package", counted)
    store.verify(built.ref.digest)
    assert calls == [built.ref.digest]

    calls.clear()
    archive_reads: list[str] = []
    original_read = package_module.zipfile.ZipFile.read

    def counted_read(archive, name, pwd=None):
        archive_reads.append(str(name))
        return original_read(archive, name, pwd=pwd)

    monkeypatch.setattr(package_module.zipfile.ZipFile, "read", counted_read)
    store.extract_to_directory(built.ref.digest, tmp_path / "extracted")
    assert calls == [built.ref.digest]
    assert len(archive_reads) == len(built.package_manifest["files"]) + 1


def test_extraction_io_failure_preserves_verified_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = _scenario(tmp_path / "source")
    built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    store = ContentAddressedPackageStore(tmp_path / "packages")
    store.put(built.archive_bytes)
    target = tmp_path / "extracted"
    original_write_bytes = Path.write_bytes

    def fail_staging_write(path: Path, data: bytes) -> int:
        if target == path or target in path.parents:
            raise OSError("simulated staging disk failure")
        return original_write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail_staging_write)

    with pytest.raises(OSError, match="simulated staging disk failure"):
        store.extract_to_directory(built.ref.digest, target)

    assert store.has(built.ref.digest)
    assert not target.exists()
    assert not (tmp_path / "packages" / "quarantine").exists()
