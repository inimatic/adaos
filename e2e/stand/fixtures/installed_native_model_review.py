"""Real installed Builder, AI owner journal and UI; one closed retained provider response."""
from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from threading import Lock

from installed_native_evolution import InstalledNativeEvolution


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bytes_digest(text):
    return "sha256:" + sha256(text.encode("utf-8")).hexdigest()


def install_isolated_personal_provider(ctx, base, provider):
    from adaos.services.ai import service as ai_service
    from adaos.services.personalization_runtime import current_user_id

    owner = "user:" + current_user_id(ctx)
    state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()).resolve()
    assert state.is_relative_to(base) and owner == "user:cw-preview-owner"
    identity = sha256(owner.encode()).hexdigest()
    ai_service._SERVICES[(str(state), owner)] = ai_service.AIService(state / "ai" / identity, owner, provider=provider)


class RetainedSemanticProvider:
    """The only provider admitted by this runtime; never a model or network client."""

    def __init__(self, retained, independent, projection):
        from adaos.services.builder.semantic_graph import digest

        self.data = retained
        self.calls = []
        self.lock = Lock()
        self.binding = "qualification:closed-retained-semantic-pm"
        assert retained["schema"] == "adaos.e2e.retained_semantic_provider_response.v1"
        assert independent["schema"] == "adaos.e2e.native_semantic_evolution_replay.v1" and independent["new_inference_calls"] == 0
        assert retained["output_mode"] == "bounded_ops"
        assert retained["project_ref"] == projection["project_ref"]
        assert retained["publication_ref"] == projection["publication_ref"] == independent["before"]["publication_ref"]
        assert retained["semantic_digest"] == projection["semantic_digest"] == independent["before"]["semantic_digest"]
        assert retained["write_properties"] == independent["admitted_properties"]
        assert {k: v for k, v in retained["provenance"].items() if k != "output_text_digest"} == {
            k: v for k, v in independent["provenance"].items() if k != "output_text_digest"}
        assert bytes_digest(retained["output_text"]) == retained["provenance"]["output_text_digest"]
        assert digest(json.loads(retained["output_text"])) == retained["provenance"]["proposal_digest"]

    def status(self):
        return {"status": "connected", "binding_ref": self.binding, "transport": "closed_retained_response"}

    def binding_ref(self):
        return self.binding

    def models(self, refresh=False):
        return [{"id": self.data["model"]}]

    def stream(self, model, inputs, instructions, cancelled, **options):
        from jsonschema import Draft202012Validator
        from adaos.services.builder.semantic_graph import digest

        assert model == self.data["model"] and options.get("expected_binding") == self.binding
        assert options.get("reasoning_effort") == self.data["reasoning_effort"]
        assert "bounded edit" in instructions and not options.get("web_search") and not cancelled.is_set()
        [request] = [json.loads(row["content"]) for row in inputs if row["role"] == "user"]
        assert request["request"] == self.data["statement"]
        assert {row["ref"]: row["properties"] for row in request["admitted_scope"]["write_masks"]} == self.data["write_properties"]
        assert request["admitted_scope"]["max_ops"] == 3 and "semantic_document" not in request
        fmt = options["text"]["format"]
        assert fmt["strict"] is True and fmt["name"] == "builder_semantic_op_proposal"
        Draft202012Validator(fmt["schema"]).validate(json.loads(self.data["output_text"]))
        with self.lock:
            assert not self.calls, "An exact replay must not submit another provider attempt"
            self.calls.append(digest({"inputs": inputs, "instructions": instructions, "format": fmt}))
        options["on_wire_request"]({"transport": "closed_retained_response", "original_job": self.data["provenance"]["followup_job"],
                                    "normalized_input_digest": self.calls[0], "new_inference": False})
        yield self.data["output_text"]


class InstalledNativeModelReview(InstalledNativeEvolution):
    request_id = "cw-installed-native-semantic-model-review"

    def __init__(self, base, source, scenario, workflow, projection, staged, independent, ctx):
        super().__init__(base, source, scenario, workflow, projection)
        for path in (staged, independent):
            assert {".tmp", "tmp"}.intersection(path.resolve().parts) and not path.resolve().is_relative_to(base)
        proof, retained = read(independent), read(staged / "provider-replay.json")
        assert read(staged / "receipt.json")["provenance"] == retained["provenance"]
        self.provider = RetainedSemanticProvider(retained, proof, projection)
        self.expected = proof["after"]
        self.baseline_change = self._change()
        install_isolated_personal_provider(ctx, base, self.provider)

    def _change(self):
        return self.workflow.prototype_edit_context("scenario", self.scenario, include_intake=True)["change"]

    def parameters(self):
        retained = self.provider.data
        return {"tool": "builder_skill:prototype_chatgpt_edit", "intent": "mutation", "dev": False,
            "request_id": self.request_id, "idempotency_key": self.request_id,
            "context": {"webspace_id": "desktop", "current_scenario": "builder"},
            "arguments": {"text": retained["statement"], "webspace_id": "desktop", "auto_apply": True,
                "expected_ui_revision": self.initial["prototype"]["head_revision"], "expected_publication_ref": self.initial_ref,
                "_meta": {"builder_selected_target": {"object_type": "scenario", "object_id": self.scenario},
                    "builder_ai_resource_ref": "ai-resource:personal-chatgpt", "builder_ai_expected_binding": self.provider.binding,
                    "builder_llm_model": retained["model"], "builder_llm_reasoning_effort": retained["reasoning_effort"],
                    "builder_subscription_output_policy": "provider_default", "builder_semantic_edit_mode": "bounded_ops",
                    "builder_semantic_write_refs": list(retained["write_properties"]),
                    "builder_semantic_write_properties": retained["write_properties"]}}}

    def source_evidence(self, admission):
        from adaos.services.builder.semantic_graph import digest

        record, model = read(admission), read(admission.with_suffix(".model.json"))
        exact = "semantic-turn-" + sha256(json.dumps(
            ["user:cw-preview-owner", "desktop", self.request_id], ensure_ascii=False).encode()).hexdigest()[:48]
        assert record["source_request"] == {"instruction": self.provider.data["statement"], "source_message_id": exact}
        assert record["require_human_decision"] is True and "prepared_request" not in record
        assert record["base_publication_ref"] == self.initial_ref
        assert model["status"] == "completed" and model["result"]["status"] == "review_ready"
        assert digest(model["result"]) == model["result_digest"]
        assert bytes_digest(model["job"]["output_text"]) == self.provider.data["provenance"]["output_text_digest"]
        return {"kind": "verified_tool_invocation", "source_id": exact, "request_id": self.request_id,
                "job_id": model["job_id"], "retained_provenance": self.provider.data["provenance"]}

    def receipt(self):
        state = super().receipt()
        return {**state, "same_change_requirements": self._change() == self.baseline_change,
                "retained_provider_replays": len(self.provider.calls), "new_inference_calls": 0,
                "independently_expected": self.expected}
