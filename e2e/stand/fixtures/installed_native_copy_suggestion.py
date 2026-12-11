"""Ordinary Web user turn with one closed, intentionally synthetic copy response."""
from __future__ import annotations

import json

from installed_native_evolution import InstalledNativeEvolution
from installed_native_model_review import install_isolated_personal_provider


class CopySuggestionProvider:
    model = "gpt-6.2-sol"
    binding = "qualification:closed-ordinary-copy-suggestion"
    statement = "Предложи короткое название для вида Instruments на английском"
    result_text = "Instrument inventory"

    def __init__(self):
        self.admitted_payloads = []
        self.attempts = 0

    def status(self):
        return {"status": "connected", "binding_ref": self.binding, "plan_enabled": True,
                "connection_state": "connected", "transport": "synthetic_ordinary_copy_suggestion"}

    def binding_ref(self):
        return self.binding

    def models(self, refresh=False):
        return [{"id": self.model, "label": "Isolated copy witness"}]

    def stream(self, model, inputs, instructions, cancelled, **options):
        from jsonschema import Draft202012Validator
        from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA

        self.attempts += 1
        assert model == self.model and options.get("expected_binding") == self.binding and not cancelled.is_set()
        assert "bounded edit" in instructions and not options.get("web_search")
        [request] = [json.loads(row["content"]) for row in inputs if row["role"] == "user"]
        expected = {"write_masks": [{"ref": "view:instruments_catalog", "properties": ["title.en"]}],
                    "max_ops": 1, "operation_kinds": ["label.set"]}
        assert request["request"] == self.statement and request["admitted_scope"] == expected
        assert "semantic_document" not in request and "records" not in request["context"]
        assert not self.admitted_payloads, "There is no second provider turn in this closed witness"
        format = options["text"]["format"]
        answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "Synthetic copy fixture, not user-facing evidence",
                  "ops": [{"kind": "label.set", "ref": "view:instruments_catalog", "locale": "en", "text": self.result_text}]}
        assert format["strict"] and format["name"] == "builder_semantic_op_proposal"
        Draft202012Validator(format["schema"]).validate(answer)
        self.admitted_payloads.append(expected)
        yield json.dumps(answer, ensure_ascii=False)


class InstalledNativeCopySuggestion(InstalledNativeEvolution):
    def __init__(self, base, source, scenario, workflow, projection, ctx):
        super().__init__(base, source, scenario, workflow, projection)
        self.ctx = ctx
        self.provider = CopySuggestionProvider()
        self.before_change = self._change()
        install_isolated_personal_provider(ctx, base, self.provider)

    def _change(self):
        row = self.workflow.prototype_edit_context("scenario", self.scenario, include_intake=True)["change"]
        return {key: value for key, value in row.items() if key != "status"}

    def configure_dialogue(self):
        from adaos.domain.personalization_access import SubjectRef
        from adaos.sdk.builder import conversation as dialogue
        from adaos.services.ai.conversation_defaults import set_default

        # Use the normal user-scoped preference and explicit subscription
        # consent. The fixture provider has no network or credentials.
        dialogue._root_dialogue = self.forbid_model
        choice = "personal::" + self.provider.model
        settings = set_default(self.ctx, SubjectRef("user", "cw-preview-owner"), choice,
                               subscription_output_accepted=True)
        assert settings["choice_id"] == choice and settings["subscription_output_accepted"] is True

    def receipt(self):
        state = self.workflow.prototype_edit_context("scenario", self.scenario)
        return {**super().receipt(), "same_change_requirements": self._change() == self.before_change,
                "change_status": state["change"]["status"],
                "synthetic_provider_attempts": self.provider.attempts,
                "synthetic_provider_requests": len(self.provider.admitted_payloads),
                "admitted_properties": self.provider.admitted_payloads, "real_inference_calls": 0}
