"""Use one closed synthetic proposal to exercise the exact live authoring wire."""
from __future__ import annotations

import json

from installed_native_activity_order import InstalledNativeActivityOrder
from installed_native_model_review import install_isolated_personal_provider


class ClosedOrderProvider:
    model = "gpt-6.2-sol"
    binding = "qualification:closed-activity-order-suggestion"
    statement = ("Предложи порядок основных панелей в «Обзор независимых результатов»: "
                 "сначала покажи независимые наблюдения.")
    order = ["group:executor_inspection", "group:parallel_observations"]

    def __init__(self):
        self.admitted_payloads = []
        self.attempts = 0

    def status(self):
        return {"status": "connected", "binding_ref": self.binding, "plan_enabled": True, "connection_state": "connected",
                "transport": "synthetic_activity_order_suggestion"}

    def binding_ref(self):
        return self.binding

    def models(self, refresh=False):
        return [{"id": self.model, "label": "Isolated order witness"}]

    def stream(self, model, inputs, instructions, cancelled, **options):
        from jsonschema import Draft202012Validator
        from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA

        self.attempts += 1
        assert self.attempts == 1 and model == self.model and options["expected_binding"] == self.binding
        assert not cancelled.is_set() and not options.get("web_search")
        assert "display order inside one existing moment role" in instructions
        [request] = [json.loads(row["content"]) for row in inputs if row["role"] == "user"]
        expected = {"write_masks": [{"ref": "moment:review", "properties": ["focal_refs"]}], "max_ops": 1,
                    "operation_kinds": ["activity.moment.members.reorder"]}
        assert request["request"] == self.statement and request["admitted_scope"] == expected
        assert "semantic_document" not in request and "records" not in request["context"]
        [target] = request["context"]["targets"]
        assert target["values"]["focal_refs"] == self.order
        assert target["captions"]["en"]["group:parallel_observations"] == "Independent observations"
        assert target["captions"]["ru"]["group:executor_inspection"] == "Обзор исполнителей"
        wire = options["text"]["format"]
        assert wire["strict"] and wire["name"] == "builder_semantic_op_proposal"
        [operation] = wire["schema"]["properties"]["ops"]["items"]["anyOf"]
        props = operation["properties"]
        assert props["role"]["enum"] == ["focal"] and props["ref"]["enum"] == ["moment:review"]
        assert props["member_refs"]["items"]["enum"] == self.order
        answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "Synthetic proposal; not review evidence",
                  "ops": [{"kind": "activity.moment.members.reorder", "ref": "moment:review", "role": "focal",
                           "member_refs": self.order[::-1]}]}
        Draft202012Validator(wire["schema"]).validate(answer)
        self.admitted_payloads.append(expected)
        yield json.dumps(answer, ensure_ascii=False)


class InstalledNativeActivityOrderSuggestion(InstalledNativeActivityOrder):
    def __init__(self, base, source, scenario, workflow, projection, ctx):
        super().__init__(base, source, scenario, workflow, projection)
        self.ctx = ctx
        self.provider = ClosedOrderProvider()
        install_isolated_personal_provider(ctx, base, self.provider)

    def configure_dialogue(self):
        from adaos.domain.personalization_access import SubjectRef
        from adaos.sdk.builder import conversation as dialogue
        from adaos.services.ai.conversation_defaults import set_default

        dialogue._root_dialogue = self.forbid_model
        choice = "personal::" + self.provider.model
        selected = set_default(self.ctx, SubjectRef("user", "cw-preview-owner"), choice, subscription_output_accepted=True)
        assert selected["choice_id"] == choice and selected["subscription_output_accepted"] is True

    def receipt(self):
        return {**super().receipt(), "real_model_requests": 0, "synthetic_provider_attempts": self.provider.attempts,
                "admitted_model_requests": self.provider.admitted_payloads}
