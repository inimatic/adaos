from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.builder import dev_dependencies


def test_scenario_bindings_deduplicate_typed_refs_and_keep_required_precedence():
    from adaos.domain.workspace_manifest import parse_scenario_skill_bindings

    bindings = parse_scenario_skill_bindings({
        "depends": ["skill:photo_skill", "photo_skill"],
        "runtime": {"skills": {
            "required": ["skill:metadata_skill", "metadata_skill"],
            "optional": ["skill:photo_skill", "skill:export_skill", "export_skill"],
        }},
    })
    assert bindings.required == ("photo_skill", "metadata_skill")
    assert bindings.optional == ("export_skill",)


class _Manager:
    def __init__(self, *, artifact_root: str = "") -> None:
        self.activated: list[str] = []
        self.declarations: dict[str, dict] = (
            {"photo_skill": {"skill": "photo_skill", "artifact_root": artifact_root}}
            if artifact_root
            else {}
        )

    def admit_dev_catalog_dependency(self, name: str) -> str:
        self.activated.append(name)
        return "B"

    def mount_dev_runtime(self, name: str) -> str:
        self.activated.append(name)
        self.declarations.setdefault(
            name,
            {"skill": name, "artifact_root": f"dev-runtime/{name}/slots/B"},
        )
        return "B"

    def dev_runtime_status(self, name: str) -> dict:
        return {
            "ready": True,
            "version": "1.2.3",
            "active_slot": "B",
        }


def _context(tmp_path: Path) -> SimpleNamespace:
    skills = tmp_path / "skills"
    skills.mkdir()
    workspace_skills = tmp_path / "workspace-skills"
    workspace_skills.mkdir()
    return SimpleNamespace(
        paths=SimpleNamespace(
            dev_skills_dir=lambda: skills,
            skills_dir=lambda: workspace_skills,
        )
    )


def _skill(root: Path, name: str) -> None:
    target = root / name
    target.mkdir()
    (target / "skill.yaml").write_text(f"name: {name}\n", encoding="utf-8")


@pytest.mark.parametrize("changed", ["none", "slot", "package", "data_binding", "unmounted"])
def test_observe_dependency_cut_is_read_only_and_checks_selected_identity(monkeypatch, tmp_path, changed):
    ctx = _context(tmp_path)
    _skill(ctx.paths.dev_skills_dir(), "photo_skill")
    (ctx.paths.dev_skills_dir() / "photo_skill" / "skill.yaml").write_text(
        "name: photo_skill\nversion: 1.2.3\n", encoding="utf-8")
    slot = "A" if changed in {"slot", "unmounted"} else "B"
    slot_root = tmp_path / "slots" / slot
    artifact_root = (tmp_path / "slots" / ("B" if changed == "unmounted" else slot)
                     / "src" / "skills" / "photo_skill")
    binding = {"ready": True, "fingerprint": "sha256:other" if changed == "data_binding" else "sha256:binding"}
    status = {"ready": True, "active": True, "active_selection_valid": True,
              "version": "1.2.3", "active_slot": slot, "resolved_manifest": str(slot_root / "resolved.manifest.json"),
              "source_manifest_digest": "sha256:source",
              "package_digest": "sha256:changed" if changed == "package" else "sha256:package"}
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(dev_dependencies, "_skill_manager", lambda: SimpleNamespace(
        dev_runtime_status=lambda _: status,
        mount_dev_runtime=lambda *_: pytest.fail("Observation must not mount or activate")))
    monkeypatch.setattr(dev_dependencies, "_skill_names", lambda *_: ["photo_skill"])
    monkeypatch.setattr(dev_dependencies, "selected_data_binding", lambda *_args, **_kwargs: binding)
    monkeypatch.setattr(dev_dependencies, "runtime_skill_declarations_snapshot",
                        lambda _, **kwargs: {"artifact_root": str(artifact_root)} if kwargs["source_scoped"] else {})
    baseline = dev_dependencies._dependency_fingerprint([{
        "name": "photo_skill", "source": "dev", "version": "1.2.3", "slot": "B",
        "ready": True, "source_manifest_digest": "sha256:source", "package_digest": "sha256:package",
    }], {"fingerprint": "sha256:binding"})
    observed = dev_dependencies.observe_dev_prototype_dependencies("photo", webspace_id="desktop-dev")
    if changed == "unmounted":
        assert observed == {"ok": False, "reason": "dependency_mount_changed"}
    else:
        assert observed["ok"] is True
        assert (observed["fingerprint"] == baseline) is (changed == "none")


@pytest.mark.parametrize("declared", ["photo_skill", "skill:photo_skill"])
def test_dev_preflight_mounts_declared_skills_without_opening_mock_provider(
    monkeypatch, tmp_path: Path, declared: str
) -> None:
    ctx = _context(tmp_path)
    _skill(ctx.paths.dev_skills_dir(), "photo_skill")
    manager = _Manager()
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(dev_dependencies, "_skill_manager", lambda: manager)
    monkeypatch.setattr(
        dev_dependencies,
        "runtime_skill_declarations_snapshot",
        lambda name, **_: dict(manager.declarations.get(name) or {}),
    )
    reloaded: list[str] = []
    monkeypatch.setattr(
        dev_dependencies,
        "_reload_dev_skill_handler",
        lambda _root, name, **_kwargs: reloaded.append(name) or {"ok": True},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "_scenario_manifest",
        lambda _scenario: {"depends": [declared], "runtime": {"skills": {"required": ["photo_skill"]}}},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "selected_data_binding",
        lambda _scenario, **_kwargs: {
            "profile_id": "mock-a",
            "mode": "mock",
            "adapter": "prototype_data",
            "external_provider_selected": False,
            "provider_opened": False,
            "ready": True,
            "implementation_mappings": [],
            "fingerprint": "sha256:mock",
        },
    )

    result = dev_dependencies.prepare_dev_prototype_dependencies(
        "photo", webspace_id="desktop-dev"
    )

    assert result["ok"] is True
    assert manager.activated == ["photo_skill"]
    assert reloaded == ["photo_skill"]
    assert result["skills"][0]["admission"] == "process_handler_reactivated"
    assert result["provider_opened"] is False
    assert result["data_binding"]["mode"] == "mock"


@pytest.mark.parametrize(
    "mode,observed_slot,checked,ready",
    [("fixture", "B", True, True), ("mock", "B", True, True),
     ("live_readonly", "B", True, False), ("fixture", "A", True, False),
     ("fixture", "B", False, False)],
)
def test_preview_service_declarations_need_an_exact_fixture_receipt(
    monkeypatch, tmp_path, mode, observed_slot, checked, ready,
):
    ctx = _context(tmp_path)
    _skill(ctx.paths.dev_skills_dir(), "photo_skill")
    manifest = ctx.paths.dev_skills_dir() / "photo_skill" / "skill.yaml"
    manifest.write_text("name: photo_skill\nversion: 1.2.3\nruntime: {kind: service}\n")
    manager = _Manager(artifact_root="previously-mounted")
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(dev_dependencies, "_skill_manager", lambda: manager)
    monkeypatch.setattr(dev_dependencies, "runtime_skill_declarations_snapshot", lambda name, **_: manager.declarations.get(name, {}))
    monkeypatch.setattr(dev_dependencies, "_scenario_manifest", lambda _: {"depends": ["photo_skill"]})
    monkeypatch.setattr(dev_dependencies, "selected_data_binding", lambda *args, **kwargs: {
        "mode": mode, "adapter": "prototype_data" if mode != "live_readonly" else "exact_cbs_mapping",
        "ready": True, "provider_opened": False, "external_provider_selected": mode == "live_readonly",
    })
    monkeypatch.setattr(dev_dependencies, "_reload_dev_skill_handler", lambda *args, **kwargs: {
        "ok": False, "reason": "service_process_owns_handlers", "service_process_only": True,
        "selection": {"version": "1.2.3", "slot": observed_slot},
        "postcheck": {"ok": checked}, "source_manifest_digest": "sha256:" + "a" * 64,
    })
    result = dev_dependencies.prepare_dev_prototype_dependencies("photo", webspace_id="desktop-dev")
    skill = result["skills"][0]
    assert result["ok"] is ready
    assert result["provider_opened"] is False
    if ready:
        assert skill["admission"] == "fixture_service_declaration"
        assert skill["service_readiness_verified"] is False
    else:
        assert "DEV service photo_skill" in skill["error"]
        assert result["remediation"] == skill["remediation"]


def test_dev_preflight_reuses_exact_mounted_process_handler(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = _context(tmp_path)
    _skill(ctx.paths.dev_skills_dir(), "photo_skill")
    manager = _Manager(artifact_root="prepared")
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(dev_dependencies, "_skill_manager", lambda: manager)
    monkeypatch.setattr(
        dev_dependencies,
        "runtime_skill_declarations_snapshot",
        lambda name, **_: dict(manager.declarations.get(name) or {}),
    )
    reloaded: list[str] = []
    monkeypatch.setattr(
        dev_dependencies,
        "_reload_dev_skill_handler",
        lambda _root, name, **_kwargs: reloaded.append(name) or {"ok": True},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "_scenario_manifest",
        lambda _scenario: {"depends": ["photo_skill"]},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "selected_data_binding",
        lambda _scenario, **_kwargs: {
            "profile_id": "mock-a",
            "mode": "mock",
            "ready": True,
            "implementation_mappings": [],
            "fingerprint": "sha256:mock",
        },
    )

    result = dev_dependencies.prepare_dev_prototype_dependencies(
        "photo", webspace_id="desktop-dev"
    )

    assert result["ok"] is True
    assert manager.activated == ["photo_skill"]
    assert reloaded == []
    assert result["skills"][0]["admission"] == "process_handler_current"


def test_dev_preflight_mounts_exact_skill_backed_cbs_but_does_not_use_it(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = _context(tmp_path)
    for name in ("photo_skill", "drive_provider_skill"):
        _skill(ctx.paths.dev_skills_dir(), name)
    manager = _Manager()
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(dev_dependencies, "_skill_manager", lambda: manager)
    monkeypatch.setattr(
        dev_dependencies,
        "runtime_skill_declarations_snapshot",
        lambda name, **_: dict(manager.declarations.get(name) or {}),
    )
    reloaded: list[str] = []
    monkeypatch.setattr(
        dev_dependencies,
        "_reload_dev_skill_handler",
        lambda _root, name, **_kwargs: reloaded.append(name) or {"ok": True},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "_scenario_manifest",
        lambda _scenario: {"depends": ["photo_skill"]},
    )
    monkeypatch.setattr(
        dev_dependencies,
        "selected_data_binding",
        lambda _scenario, **_kwargs: {
            "profile_id": "drive-readonly",
            "mode": "live_readonly",
            "adapter": "exact_cbs_mapping",
            "external_provider_selected": True,
            "provider_opened": False,
            "ready": True,
            "implementation_mappings": [
                {
                    "logical_ref": "photos.read",
                    "implementation_ref": "skill:drive_provider_skill.read_items@2.0.0",
                    "status": "mapped",
                }
            ],
            "fingerprint": "sha256:drive",
        },
    )

    result = dev_dependencies.prepare_dev_prototype_dependencies(
        "photo", webspace_id="desktop-dev"
    )

    assert result["ok"] is True
    assert manager.activated == ["photo_skill", "drive_provider_skill"]
    assert reloaded == ["photo_skill", "drive_provider_skill"]
    assert result["provider_opened"] is False
    assert result["data_binding"]["adapter"] == "exact_cbs_mapping"


def test_data_binding_fingerprint_changes_with_exact_provider(monkeypatch) -> None:
    from adaos.services.builder import workflow

    base = {
        "selected_profile_id": "drive",
        "selected_mode": "live_readonly",
        "generation": 4,
        "profiles": [
            {
                "profile_id": "drive",
                "mode": "live_readonly",
                "logical_schema_ref": "schema:photos",
                "source_ref": "provider-account:drive/a",
                "capabilities": ["photos.read"],
                "read_policy": "scoped_live",
                "write_policy": "none",
                "implementation_mappings": [
                    {
                        "logical_ref": "photos.read",
                        "implementation_ref": "skill:adaos_drive.read",
                        "status": "mapped",
                    }
                ],
            }
        ],
    }

    class Service:
        @classmethod
        def from_context(cls):
            return cls()

        def describe(self, *_args):
            return {"data_binding": base}

    monkeypatch.setattr(workflow, "BuilderWorkflowService", Service)
    first = dev_dependencies.selected_data_binding("photos")
    base["profiles"][0]["source_ref"] = "provider-account:drive/b"
    second = dev_dependencies.selected_data_binding("photos")

    assert first["source_ref"] == "provider-account:drive/a"
    assert second["source_ref"] == "provider-account:drive/b"
    assert first["fingerprint"] != second["fingerprint"]


def test_materialized_binding_receipt_invalidates_on_authority_change(
    monkeypatch, tmp_path: Path
) -> None:
    workflow_path = tmp_path / "workflow.json"
    selection_path = tmp_path / "selection.json"
    workflow_path.write_text('{"generation":1}\n', encoding="utf-8")
    selection_path.write_text('{"generation":1}\n', encoding="utf-8")
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(dev_dependencies, "get_ctx", lambda: ctx)
    monkeypatch.setattr(
        dev_dependencies,
        "_binding_authority_paths",
        lambda *_args, **_kwargs: (workflow_path, selection_path, "desktop"),
    )
    binding = {
        "profile_id": "fixture",
        "mode": "fixture",
        "ready": True,
        "fingerprint": "sha256:fixture",
        "source_webspace_id": "desktop",
        "implementation_mappings": [],
    }

    assert dev_dependencies.remember_materialized_data_binding(
        "photos", webspace_id="desktop-dev", binding=binding
    )
    assert dev_dependencies._read_materialized_data_binding(
        "photos", webspace_id="desktop-dev"
    ) == binding

    workflow_path.write_text('{"generation":200}\n', encoding="utf-8")
    assert (
        dev_dependencies._read_materialized_data_binding(
            "photos", webspace_id="desktop-dev"
        )
        is None
    )

    assert dev_dependencies.remember_materialized_data_binding(
        "photos", webspace_id="desktop-dev", binding=binding
    )
    selection_path.write_text('{"generation":300}\n', encoding="utf-8")
    assert (
        dev_dependencies._read_materialized_data_binding(
            "photos", webspace_id="desktop-dev"
        )
        is None
    )


def test_binding_applies_only_to_its_declared_implementation_skill() -> None:
    binding = {
        "implementation_mappings": [
            {
                "logical_ref": "media.catalog",
                "implementation_ref": "skill:media_center_skill:fixture",
                "status": "fixture_only",
            }
        ]
    }

    assert dev_dependencies.data_binding_applies_to_skill(
        binding, "media_center_skill"
    )
    assert not dev_dependencies.data_binding_applies_to_skill(
        binding, "media_control_skill"
    )


def test_webspace_profile_selection_overrides_project_default(monkeypatch) -> None:
    from adaos.services.builder import preview_data_profiles, workflow

    binding = {
        "selected_profile_id": "mock",
        "selected_mode": "mock",
        "generation": 7,
        "profiles": [
            {
                "profile_id": "mock",
                "mode": "mock",
                "logical_schema_ref": "schema:photos",
                "source_ref": "fixture:photos",
                "capabilities": [],
                "implementation_mappings": [],
            },
            {
                "profile_id": "drive",
                "mode": "live_readonly",
                "logical_schema_ref": "schema:photos",
                "source_ref": "provider-account:drive/a",
                "capabilities": ["photos.read"],
                "read_policy": "scoped_live",
                "write_policy": "none",
                "implementation_mappings": [
                    {
                        "logical_ref": "photos.read",
                        "implementation_ref": "skill:adaos_drive.read",
                        "status": "mapped",
                    }
                ],
            },
        ],
    }

    class WorkflowService:
        @classmethod
        def from_context(cls):
            return cls()

        def describe(self, *_args):
            return {"data_binding": binding}

    class SelectionService:
        @classmethod
        def from_context(cls):
            return cls()

        def projection(self, scenario_id, *, webspace_id):
            assert (scenario_id, webspace_id) == ("photos", "desktop-dev")
            return {
                "profile_id": "drive",
                "generation": 3,
                "source_webspace_id": "desktop",
            }

    monkeypatch.setattr(workflow, "BuilderWorkflowService", WorkflowService)
    monkeypatch.setattr(
        preview_data_profiles,
        "BuilderPreviewDataProfileService",
        SelectionService,
    )

    result = dev_dependencies.selected_data_binding(
        "photos",
        webspace_id="desktop-dev",
    )

    assert result["profile_id"] == "drive"
    assert result["mode"] == "live_readonly"
    assert result["selection_generation"] == 3
    assert result["source_webspace_id"] == "desktop"


def test_incomplete_external_binding_fails_before_skill_activation(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        dev_dependencies,
        "selected_data_binding",
        lambda _scenario, **_kwargs: {
            "profile_id": "broken",
            "mode": "live_readonly",
            "ready": False,
            "fingerprint": "sha256:broken",
        },
    )

    result = dev_dependencies.prepare_dev_prototype_dependencies(
        "photo", webspace_id="desktop-dev"
    )

    assert result["ok"] is False
    assert result["error"] == "builder_data_binding_incomplete"
