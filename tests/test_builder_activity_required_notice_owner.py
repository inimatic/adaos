"""Join closed authoring stages to the actual Core owner of the working Prototype."""
from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.activity_required_notice_conformance import notice_candidate, notice_input
from adaos.sdk.builder import prototype
from adaos.services.builder.generation_authoring import (
    commit_generation_publication, generation_publication_projection, prepare_generation_publication,
)
from adaos.services.builder.generation_plan import admit_generation_input
from adaos.services.builder.generation_profiles import profile_metadata
from adaos.services.builder.generation_runs import GenerationRuns
from adaos.services.builder.interpretation_delivery import DISPLAY_AUTHORITY_TYPED_NAME
from adaos.services.builder.interpretation_runs import InterpretationRuns
from adaos.services.builder.provider_jobs import PlannedBuilderJobs
from adaos.services.builder.task_pipeline import prepare_generation_request
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.policy.invocation import verified_invocation
from test_builder_display_authority_delivery import wire
from test_builder_generation_authoring import source_bytes
from test_builder_generation_runs import generation_rows
from test_builder_interpretation_runs import planned
from test_builder_workflow import workflow_project  # noqa: F401


@pytest.mark.parametrize("later_change", [False, True])
def test_closed_builder_authoring_has_an_exact_working_edition_or_a_stale_stop(workflow_project, tmp_path, later_change):
    workflow, root = workflow_project
    planned(workflow)
    def authored_source():
        # This old workflow fixture also keeps its operational Run observation
        # mirror next to source. Its exact updates are not app authoring.
        return {key: value for key, value in source_bytes(root).items() if key != "prompt_state.json"}

    frozen_tree = authored_source()
    before = workflow.lifecycle_state("scenario", "recipes")
    actor_turn = "m.required-notice-author"
    intent, _, first_answer, _, clause = notice_input("scenario:recipes", source_ref=actor_turn)
    reasoning = {"effort": "low"}
    provider_calls = []
    responses = {}

    class ClosedProvider:
        candidate = None

        def submit(self, messages, **options):
            settings = options["text"]["format"]
            assert settings["strict"] and options["model"] == "closed-authoring"
            assert not options.get("tools") and options.get("provider_max_attempts", 1) == 1
            extra = {}
            if settings["name"] == DISPLAY_AUTHORITY_TYPED_NAME:
                assert not provider_calls
                answer = wire(first_answer)
                job = "closed-interpretation"
            else:
                assert self.candidate and provider_calls == ["closed-interpretation"]
                answer = self.candidate
                job = "closed-semantic-candidate"
                extra["context_admission"] = admit_generation_input(messages, model=options["model"], text=options["text"],
                    reasoning=options["reasoning"], tools=options["tools"], tool_choice=options["tool_choice"],
                    transport="personal", plan=options["generation_plan"])
            Draft202012Validator(settings["schema"]).validate(answer)
            provider_calls.append(job)
            responses[job] = json.dumps(answer, ensure_ascii=False)
            return {"job_id": job, "status": "queued", **extra}

        def wait(self, job_id, **_options):
            return {"job_id": job_id, "status": "succeeded", "output_text": responses[job_id],
                    "telemetry": {"provider_calls": 1, "usage": {"input_tokens": 0, "output_tokens": 0}}}

    provider = ClosedProvider()
    journal = tmp_path / "required-notice-journal"
    stable = {"semantic_invariants": prototype.semantic_generation_guidance()}
    request = {"output_mode": "semantic_v2", "base_request": {}, "dynamic_request": {"instruction": intent["statement"]},
        "system_prompt": "Closed conformance case. Return only the admitted semantic candidate.",
        "stable_user_prompt": json.dumps({"stable_builder_context": stable})}
    metadata = {**profile_metadata("s2-inline-activity-observation-v5-display-authority"), "builder_task_pipeline": "1",
                "builder_ai_resource_ref": "ai-resource:personal-chatgpt", "prototype_intent": intent,
                "builder_generation_run_protocol": "v1"}
    runs = GenerationRuns(workflow)
    with verified_invocation(request_id="isolated-required-notice", idempotency_key=None):
        plan = prepare_generation_request(request, metadata=metadata, model="closed-authoring", reasoning=reasoning,
            provider=provider, journal_dir=journal, run_observer=InterpretationRuns(workflow), generation_run_observer=runs)
        assert provider_calls == ["closed-interpretation"] and generation_rows(workflow)[0]["status"] == "queued"
        assert workflow.lifecycle_state("scenario", "recipes")["prototype"] == before["prototype"]
        brief = plan["prototype_brief"]
        provider.candidate = notice_candidate(brief, clause)
        schema = plan["provider_output_schema"]
        assert "layout" not in schema["properties"] and "requirement_bindings" in schema["properties"]
        assert "in the initial activity body's essential guidance" in plan["user_prompt"]
        entries = [("system", plan["system_prompt"]), ("user", plan["stable_user_prompt"]),
                   ("user", plan["capability_user_prompt"]), ("user", plan["user_prompt"])]
        messages = [{"role": role, "content": content} for role, content in entries]
        request_id = "closed-required-notice-candidate"
        jobs = PlannedBuilderJobs(provider, plan["generation_plan"], journal, run_observer=runs)
        submitted = jobs.submit(messages, model="closed-authoring", reasoning=reasoning, request_id=request_id, tools=[],
            tool_choice="none", text={"format": {"type": "json_schema", "name": "builder-semantic-candidate", "strict": True, "schema": schema}})
        result = jobs.wait(submitted["job_id"])
        assert provider_calls == ["closed-interpretation", "closed-semantic-candidate"]
        assert workflow.lifecycle_state("scenario", "recipes")["prototype"] == before["prototype"]
        args = {"journal_dir": journal, "request_id": request_id, "output_ref": result["generation_output"]["output_ref"]}
        preparation = prepare_generation_publication(workflow, **args)
        assert not preparation["head_advanced"]
        assert preparation == prepare_generation_publication(workflow, **args)
        assert authored_source() == frozen_tree
        assert workflow.lifecycle_state("scenario", "recipes")["prototype"] == before["prototype"]
        if later_change:
            planned(workflow, "CH-after-the-model")
            new_scope = workflow.lifecycle_state("scenario", "recipes")
            with pytest.raises(BuilderWorkflowError, match="stale Builder action generation before authority adoption"):
                commit_generation_publication(workflow, **args, publication_ref=preparation["publication_ref"])
            assert workflow.lifecycle_state("scenario", "recipes") == new_scope
            assert authored_source() == frozen_tree and len(provider_calls) == 2
            return
        published = commit_generation_publication(workflow, **args, publication_ref=preparation["publication_ref"])
        assert published["committed"] and published["run_id"] == submitted["execution_run_binding"]["run_id"]
        assert commit_generation_publication(workflow, **args, publication_ref=preparation["publication_ref"])["duplicate"]
    after = workflow.lifecycle_state("scenario", "recipes")
    edition = generation_publication_projection(workflow, publication_ref=preparation["publication_ref"])
    assert edition["is_current"] and edition["prototype_brief"] == brief
    assert edition["semantic_document"]["layout"] == brief["interface_context"]["layout"]
    assert not edition["semantic_document"]["views"] and not edition["semantic_document"]["automation_requirements"]
    assert not after["prototype"]["stable"]
    assert after["automation"] == before["automation"] and after["delivery"] == before["delivery"]
    assert authored_source() == frozen_tree and len(provider_calls) == 2
