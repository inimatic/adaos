from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

import pytest

from adaos.domain.artifact_release import (
    ArtifactSourceRef,
    canonical_json_bytes,
    sha256_digest,
)
from adaos.domain.capability_binding_state import (
    BindingDefinition,
    CapabilityContract,
)
from adaos.services.artifact_pipeline import (
    PackageBuildError,
    PackageVerificationError,
    build_artifact_package,
    verify_artifact_package,
)
from adaos.services.artifact_pipeline.cbs_authoring import (
    BINDING_OUTPUT_PATH,
    CAPABILITY_OUTPUT_PATH,
    CBS_PROVIDER_AUTHORING_PATH,
)
from adaos.services.artifact_pipeline.packages import artifact_source_snapshot


def _source() -> ArtifactSourceRef:
    return ArtifactSourceRef(
        forge="local",
        repository="inimatic/cbs-authoring-test",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("skills/",),
    )


@pytest.mark.parametrize("extra, message", [
    ("\nschema: adaos.cbs.provider_authoring.v1\n", "duplicate key"),
    ("\ninjected: !!python/object/apply:builtins.str [must-not-run]\n", "cannot parse"),
])
def test_accelerated_cbs_parser_retains_unique_keys_and_safe_constructors(tmp_path, extra, message):
    skill = _skill(tmp_path, name="safe_provider", physical_member="handlers/main.py")
    path = skill / CBS_PROVIDER_AUTHORING_PATH
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    with pytest.raises(PackageBuildError, match=message):
        build_artifact_package(skill, kind="skill", source_ref=_source())


def test_runtime_source_staging_cannot_bypass_compiler_owned_contract_parity(tmp_path):
    from types import SimpleNamespace
    from adaos.services.artifact_pipeline.cbs_authoring import compile_cbs_provider_files
    from adaos.services.skill.manager import SkillManager
    source = _skill(tmp_path / "source", name="mail_skill", physical_member="handlers/main.py")
    files = {path.relative_to(source).as_posix(): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    compiled = compile_cbs_provider_files(files, kind="skill")
    for name, content in compiled.generated_files.items():
        (source / name).write_bytes(content)
    manifest = source / "skill.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("query: {type: string}", "query: {type: boolean}"), encoding="utf-8")
    slot = SimpleNamespace(src_dir=tmp_path / "slot/src")
    slot.src_dir.mkdir(parents=True)
    prior = slot.src_dir / "keep.txt"
    prior.write_text("previous prepared candidate", encoding="utf-8")
    manager = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=SimpleNamespace())
    with pytest.raises(PackageBuildError, match="compiler-owned CBS outputs differ"):
        manager._stage_skill_sources(source, slot)
    assert prior.read_text(encoding="utf-8") == "previous prepared candidate"


def _declare_state_contract(skill: Path):
    import yaml
    from test_capability_binding_state_contracts import _capability, _definition, _state_contract

    authoring = skill / CBS_PROVIDER_AUTHORING_PATH
    descriptor = yaml.safe_load(authoring.read_text(encoding="utf-8"))
    contract = _state_contract()
    member = "contracts/state/records.json"
    descriptor["state_contracts"] = [member]
    descriptor["capability"]["state_ports"] = _capability().to_dict()["state_ports"]
    descriptor["binding"]["state_support"] = _definition().to_dict()["state_support"]
    authoring.write_text(yaml.safe_dump(descriptor), encoding="utf-8")
    path = skill / member
    path.parent.mkdir()
    path.write_bytes(canonical_json_bytes(contract.to_dict()))
    return contract


def test_verified_provider_exposes_its_declared_portable_state_contract(tmp_path):
    import yaml

    skill = _skill(tmp_path, name="mail_skill", physical_member="handlers/main.py")
    contract = _declare_state_contract(skill)
    package = build_artifact_package(skill, kind="skill", source_ref=_source())
    verified = verify_artifact_package(package.archive_bytes, expected_digest=package.ref.digest)
    assert verified.cbs_state_contracts == (contract,)

    authoring = skill / CBS_PROVIDER_AUTHORING_PATH
    descriptor = yaml.safe_load(authoring.read_text(encoding="utf-8"))
    descriptor["capability"].pop("state_ports")
    authoring.write_text(yaml.safe_dump(descriptor), encoding="utf-8")
    with pytest.raises(PackageBuildError, match="StateContract has no matching provider state port"):
        build_artifact_package(skill, kind="skill", source_ref=_source())


def _descriptor(*, physical_member: str) -> str:
    return f"""\
schema: adaos.cbs.provider_authoring.v1
authorship:
  origin: builder_inferred
capability:
  ref: capability:mail.messages.manage
  version: 1.0.0
  title: Manage mail messages
  operations:
    - operation_id: list_messages
      tool: list_messages
      errors: [permission_denied, provider_unavailable]
    - operation_id: send_message
      tool: send_message
      errors: [permission_denied, send_unconfirmed]
  invariants:
    - credentials never cross the provider boundary
  effects:
    - reads and sends mail through an authorized account
  authority_requirements: [providers.google.gmail]
  conformance_refs: [scenario:mail.messages.manage.v1]
binding:
  ref: binding-definition:mail.messages.google-gmail
  version: 1.0.0
  entry_protocol: adaos.skill.tools.v1
  logical_entrypoint: mail.messages.google
  physical_member: {physical_member}
  modes: [production]
  profile_classes: [local, public-connected]
  provider_features: [oauth_pkce, send_idempotency]
  ingress_ports:
    - name: authorization_return
      profile_ref: ingress-profile:oauth.authorization-code.google@1
      required_guarantees:
        single_use: true
        local_acceptance: true
  conformance_obligations: [capability_conformance]
"""


def _skill(root: Path, *, name: str, physical_member: str) -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        f"""\
name: {name}
version: 1.0.0
capabilities: [providers.google.gmail]
tools:
  - name: list_messages
    input_schema:
      type: object
      properties:
        query: {{type: string}}
      additionalProperties: false
    output_schema:
      type: object
      required: [items]
      properties:
        items: {{type: array}}
      additionalProperties: false
  - name: send_message
    input_schema:
      type: object
      required: [command_id]
      properties:
        command_id: {{type: string}}
      additionalProperties: false
    output_schema:
      type: object
      required: [status]
      properties:
        status: {{enum: [confirmed, unknown]}}
      additionalProperties: false
""",
        encoding="utf-8",
    )
    member = skill / physical_member
    member.parent.mkdir(parents=True, exist_ok=True)
    member.write_text("def invoke(payload):\n    return payload\n", encoding="utf-8")
    contracts = skill / "contracts"
    contracts.mkdir()
    (contracts / "provider.cbs.yaml").write_text(
        _descriptor(physical_member=physical_member), encoding="utf-8"
    )
    return skill


def _archive_with_replaced_file(
    archive_bytes: bytes, *, path: str, replacement: bytes
) -> bytes:
    with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as source:
        files = {name: source.read(name) for name in source.namelist()}
    manifest = json.loads(files[".adaos/package-manifest.json"])
    files[path] = replacement
    for record in manifest["files"]:
        if record["path"] == path:
            record["size"] = len(replacement)
            record["digest"] = sha256_digest(replacement)
    files[".adaos/package-manifest.json"] = canonical_json_bytes(manifest)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, data in files.items():
            target.writestr(name, data)
    return output.getvalue()


def test_compact_provider_compiles_canonical_contracts_and_exact_delivery(
    tmp_path: Path,
) -> None:
    skill = _skill(
        tmp_path, name="gmail_local_provider", physical_member="handlers/main.py"
    )

    built = build_artifact_package(skill, kind="skill", source_ref=_source())
    verified = verify_artifact_package(
        built.archive_bytes, expected_digest=built.ref.digest
    )

    assert built.binding_deliveries == verified.binding_deliveries
    assert verified.cbs_operation_bindings == (
        ("list_messages", "list_messages"), ("send_message", "send_message"),
    )
    policies = dict(verified.cbs_operation_policies)
    assert set(policies) == {"list_messages", "send_message"}
    assert policies["list_messages"].to_dict() == {
        "side_effects": "", "approval_scope": {}, "permissions": ["providers.google.gmail"],
        "application_access": {}, "permissions_source": "resolved_manifest",
    }
    assert policies["list_messages"].digest == sha256_digest(policies["list_messages"].encoded)
    assert len(built.binding_deliveries) == 1
    delivery = built.binding_deliveries[0]
    assert delivery.package_digest == built.ref.digest
    assert delivery.to_dict()["physical_member"] == "handlers/main.py"
    assert "cbs" not in built.package_manifest
    with zipfile.ZipFile(io.BytesIO(built.archive_bytes), "r") as archive:
        capability = CapabilityContract.from_mapping(
            json.loads(archive.read(CAPABILITY_OUTPUT_PATH))
        )
        binding = BindingDefinition.from_mapping(
            json.loads(archive.read(BINDING_OUTPUT_PATH))
        )
    assert [item["operation_id"] for item in capability.to_dict()["operations"]] == [
        "list_messages",
        "send_message",
    ]
    assert binding.digest == delivery.binding_definition_digest
    assert binding.to_dict()["ingress_ports"] == [
        {
            "name": "authorization_return",
            "profile_ref": "ingress-profile:oauth.authorization-code.google@1",
            "required_guarantees": {
                "single_use": True,
                "local_acceptance": True,
            },
        }
    ]


def test_verified_operation_alias_comes_from_package_not_portable_tool_name(tmp_path):
    skill = _skill(tmp_path, name="mail_alias_provider", physical_member="handlers/main.py")
    descriptor = skill / CBS_PROVIDER_AUTHORING_PATH
    descriptor.write_text(
        descriptor.read_text(encoding="utf-8").replace(
            "operation_id: list_messages", "operation_id: messages.list",
        ),
        encoding="utf-8",
    )
    built = build_artifact_package(skill, kind="skill", source_ref=_source())
    verified = verify_artifact_package(built.archive_bytes, expected_digest=built.ref.digest)
    assert verified.cbs_operation_bindings == (
        ("messages.list", "list_messages"), ("send_message", "send_message"),
    )
    assert verified.ref == built.ref
    assert verified.binding_deliveries == built.binding_deliveries
    # The archive format, generated portable records and delivery templates
    # remain the original format: the verifier derives the operation map.
    assert "operation_bindings" not in json.dumps(verified.package_manifest)
    with zipfile.ZipFile(io.BytesIO(built.archive_bytes)) as archive:
        capability = CapabilityContract.from_mapping(json.loads(archive.read(CAPABILITY_OUTPUT_PATH)))
    assert {item["operation_id"] for item in capability.to_dict()["operations"]} == {
        "messages.list", "send_message",
    }


def test_compilation_is_deterministic_and_package_relocation_preserves_definition(
    tmp_path: Path,
) -> None:
    first_root = _skill(
        tmp_path, name="gmail_provider_a", physical_member="handlers/main.py"
    )
    second_root = _skill(
        tmp_path, name="gmail_provider_b", physical_member="runtime/gmail.py"
    )

    first = build_artifact_package(first_root, kind="skill", source_ref=_source())
    repeated = build_artifact_package(first_root, kind="skill", source_ref=_source())
    second = build_artifact_package(second_root, kind="skill", source_ref=_source())

    assert first.ref.digest == repeated.ref.digest
    assert first.binding_deliveries == repeated.binding_deliveries
    assert first.binding_deliveries[0].binding_definition_digest == (
        second.binding_deliveries[0].binding_definition_digest
    )
    assert first.ref.digest != second.ref.digest
    assert first.binding_deliveries[0].digest != second.binding_deliveries[0].digest
    snapshot = artifact_source_snapshot(first_root)
    assert {item["path"] for item in snapshot["files"]}.issuperset(
        {CBS_PROVIDER_AUTHORING_PATH, CAPABILITY_OUTPUT_PATH, BINDING_OUTPUT_PATH}
    )


def test_verifier_recompiles_generated_contracts_instead_of_trusting_package(
    tmp_path: Path,
) -> None:
    skill = _skill(
        tmp_path, name="gmail_tamper_provider", physical_member="handlers/main.py"
    )
    built = build_artifact_package(skill, kind="skill", source_ref=_source())
    tampered = _archive_with_replaced_file(
        built.archive_bytes,
        path=CAPABILITY_OUTPUT_PATH,
        replacement=b'{"schema":"adaos.capability.contract.v1"}',
    )

    with pytest.raises(
        PackageVerificationError, match="compiler-owned CBS outputs differ"
    ):
        verify_artifact_package(tampered)


def test_promoted_materialization_can_be_rebuilt_with_compiler_outputs(
    tmp_path: Path,
) -> None:
    skill = _skill(
        tmp_path, name="gmail_materialized_provider", physical_member="handlers/main.py"
    )
    built = build_artifact_package(skill, kind="skill", source_ref=_source())
    materialized = tmp_path / "materialized"
    materialized.mkdir()
    with zipfile.ZipFile(io.BytesIO(built.archive_bytes), "r") as archive:
        for name in archive.namelist():
            if name == ".adaos/package-manifest.json":
                continue
            target = materialized / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))

    default_rebuilt = build_artifact_package(
        materialized,
        kind="skill",
        source_ref=_source(),
    )

    rebuilt = build_artifact_package(
        materialized,
        kind="skill",
        source_ref=_source(),
        accept_compiler_outputs=True,
    )
    snapshot = artifact_source_snapshot(
        materialized,
        accept_compiler_outputs=True,
    )

    assert default_rebuilt.ref == built.ref
    assert default_rebuilt.archive_bytes == built.archive_bytes
    assert rebuilt.ref == built.ref
    assert rebuilt.archive_bytes == built.archive_bytes
    paths = [item["path"] for item in snapshot["files"]]
    assert paths.count(CAPABILITY_OUTPUT_PATH) == 1
    assert paths.count(BINDING_OUTPUT_PATH) == 1


def test_compiler_rejects_owned_outputs_and_undeclared_authority(
    tmp_path: Path,
) -> None:
    skill = _skill(
        tmp_path, name="gmail_invalid_provider", physical_member="handlers/main.py"
    )
    (skill / CAPABILITY_OUTPUT_PATH).write_text("{}", encoding="utf-8")
    with pytest.raises(PackageBuildError, match="differ from compact source"):
        build_artifact_package(skill, kind="skill", source_ref=_source())

    (skill / CAPABILITY_OUTPUT_PATH).unlink()
    manifest = (skill / "skill.yaml").read_text(encoding="utf-8")
    (skill / "skill.yaml").write_text(
        manifest.replace(
            "capabilities: [providers.google.gmail]", "capabilities: [workspace.read]"
        ),
        encoding="utf-8",
    )
    with pytest.raises(PackageBuildError, match="absent from skill.yaml capabilities"):
        build_artifact_package(skill, kind="skill", source_ref=_source())
