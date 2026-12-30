import hashlib
import json
from types import SimpleNamespace

from adaos.services.artifact_pipeline.storage import atomic_write_json, read_atomic_json
from adaos.services.builder import prototype_visual_review as visual
from adaos.services.development_feedback import DevelopmentFeedbackService


def test_review_uses_the_rendered_preview_digest(tmp_path, monkeypatch):
    source, preview, scenario, revision = "desktop", "desktop-dev", "drive", "002"
    canonical_digest = "sha256:" + "a" * 64
    rendered_digest = "sha256:" + "b" * 64
    publication = {"is_current": True, "project_ref": "scenario:drive", "revision": revision,
                   "webui_digest": canonical_digest}
    submitted = []
    workbench = SimpleNamespace(state_dir=tmp_path, relationships=SimpleNamespace(
        require_preview_target=lambda _: SimpleNamespace(source_webspace_id=source)),
        observed_prototype_preview=lambda *_: {"status": "ready", "operation_id": "preview-1",
                                                "evidence": {"ui_digest": rendered_digest}})
    studio = SimpleNamespace(workflow=SimpleNamespace(lifecycle_state=lambda *_: {
        "prototype": {"publication_ref": "publication:test"},
    }))
    monkeypatch.setattr(visual.BuilderUIStudioService, "from_context", lambda: studio)
    monkeypatch.setattr(visual, "generation_publication_projection", lambda *a, **k: publication)
    monkeypatch.setattr(visual, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(visual, "_ACTIVE", set())
    monkeypatch.setattr(visual, "_EXECUTOR", SimpleNamespace(submit=lambda _, *values: submitted.append(values)))

    visual.enqueue_review(workbench, source=source, preview=preview, scenario=scenario,
                          revision=revision, operation_id="preview-1")

    assert visual.review_status(tmp_path, preview, scenario, revision, canonical_digest) == {"status": "idle"}
    assert visual.review_status(tmp_path, preview, scenario, revision, rendered_digest)["status"] == "queued"
    assert submitted[0][3] is publication


def test_review_migrates_a_retired_default_model_and_stages_only_once(tmp_path, monkeypatch):
    source = "desktop"
    preview = "desktop-dev"
    digest = "sha256:" + "a" * 64
    revision = "002"
    publication = {"project_ref": "scenario:drive", "webui": {"fixture": True}, "prototype_brief": {"goal": "Browse files"}}
    path = visual._review_path(tmp_path, preview, "drive", revision, digest)
    scope = {"source": source, "preview": preview, "scenario": "drive", "revision": revision,
             "ui_digest": digest, "publication_ref": "publication:test", "operation_id": "preview-1"}
    monkeypatch.delenv("ADAOS_BUILDER_VISUAL_REVIEW_MODEL", raising=False)
    atomic_write_json(path, {"status": "queued", "scope": scope, "model": None,
                             "job_id": "retired-model-job"})
    requests = []
    stages = []

    def capture(*args):
        evidence = []
        for name in visual._IMAGE_NAMES:
            screenshot = tmp_path / name
            image = b"\x89PNG\r\n\x1a\n" + name.encode()
            screenshot.write_bytes(image)
            evidence.append({"name": name, "path": str(screenshot), "bytes": len(image),
                             "sha256": "sha256:" + hashlib.sha256(image).hexdigest()})
        return evidence

    def submit(messages, **kwargs):
        requests.append((messages, kwargs))
        return {"job_id": "review-job"}

    response = {
        "assessment": "The file rows leave little space for results",
        "refine": True, "density": "compact", "emphasis": "quiet",
        "findings": [{"stage": "components", "observation": "The selected row wraps on compact",
                      "hypothesis": "The table may lack a compact row treatment", "viewport": "compact"}],
    }
    workbench = SimpleNamespace(state_dir=tmp_path, observed_prototype_preview=lambda *args: {
        "status": "ready", "operation_id": "preview-1", "evidence": {"ui_digest": digest},
    })
    studio = SimpleNamespace(create_style_experiment=lambda **kwargs: {"experiment_id": "UIX-000000000001"},
                             stage=lambda experiment_id: stages.append(experiment_id) or {"revision": "EXP-test"})
    monkeypatch.setattr(visual, "_mock_profile", lambda scope: ["default-mock", 0, 0])
    monkeypatch.setattr(visual, "_capture", capture)
    monkeypatch.setattr(visual, "compact_webui_inventory", lambda webui: {})
    monkeypatch.setattr(visual.llm_client, "submit_response_job", submit)
    def wait(job_id, **kwargs):
        if job_id == "retired-model-job":
            return {"status": "failed", "error": {"error": {"code": "model_not_found"}}}
        return {"status": "succeeded", "output_text": json.dumps(response)}

    monkeypatch.setattr(visual.llm_client, "wait_response_job", wait)
    visual._run_review(path, workbench, studio, publication, "subnet")
    visual._run_review(path, workbench, studio, publication, "subnet")
    assert len(requests) == len(stages) == 1
    messages, options = requests[0]
    images = messages[1]["content"][1:]
    assert len(images) == 2 and all(part["image_url"].startswith("data:image/png;base64,") for part in images)
    assert options["model"] == "gpt-6-astra"
    assert options["reasoning"] == {"effort": "high"}
    assert options["request_id"].endswith("-replacement")
    assert read_atomic_json(path)["unavailable_model_job_id"] == "retired-model-job"
    assert visual.review_status(tmp_path, preview, "drive", revision, digest)["staged_revision"] == "EXP-test"
    records = read_atomic_json(DevelopmentFeedbackService(tmp_path).state_path)["records"]
    finding = next(iter(records.values()))
    assert finding["source"] == "pre_codex_llm"
    assert finding["target_refs"] == ["scenario:drive"]
    assert "Hypothesis:" in finding["details"]
