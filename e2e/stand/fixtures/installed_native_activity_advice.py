"""Installed Builder tip authoring, with one closed and minimally scoped response."""
from __future__ import annotations

import copy
import json

from installed_native_evolution import InstalledNativeEvolution
from installed_native_model_review import install_isolated_personal_provider, read


class ClosedAdviceProvider:
    model = "gpt-6.2-sol"
    binding = "qualification:closed-activity-advice-suggestion"
    request = "Предложи короткую подсказку для этапа «Запуск» на русском: проще и короче."
    old_text = "Можно вернуться к сведениям о {work}, не принимая решение."
    proposal = "Сверьте {work} перед выбором."

    def __init__(self):
        self.requests = []
        self.attempts = 0

    def status(self):
        return {"status": "connected", "binding_ref": self.binding, "plan_enabled": True,
                "connection_state": "connected", "transport": "synthetic_activity_advice_suggestion"}

    def binding_ref(self):
        return self.binding

    def models(self, refresh=False):
        return [{"id": self.model, "label": "Isolated tip witness"}]

    def stream(self, model, inputs, instructions, cancelled, **options):
        from jsonschema import Draft202012Validator
        from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA
        from adaos.services.builder.semantic_graph import MOMENT_ADVICE_COPY

        self.attempts += 1
        assert self.attempts == 1 and model == self.model and options["expected_binding"] == self.binding
        assert not cancelled.is_set() and not options.get("web_search")
        assert "Never fill them in" in instructions
        [contents] = [json.loads(row["content"]) for row in inputs if row["role"] == "user"]
        scope = {"write_masks": [{"ref": "moment:launch", "properties": ["advice.ru"]}], "max_ops": 1,
                 "operation_kinds": [MOMENT_ADVICE_COPY]}
        context = {"ref": "moment:launch", "values": {"advice.ru": self.old_text}, "template_parameters": ["work"]}
        # Not even the resource ref or the translated parameter value may leave
        # Core. The provider needs the name and existing template, not the data.
        assert contents == {"request": self.request, "admitted_scope": scope, "context": context}
        format_ = options["text"]["format"]
        assert format_["strict"] and format_["name"] == "builder_semantic_op_proposal"
        op = {"kind": MOMENT_ADVICE_COPY, "ref": "moment:launch", "locale": "ru", "text": self.proposal}
        answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "Synthetic tip, not approval", "ops": [op]}
        validator = Draft202012Validator(format_["schema"])
        validator.validate(answer)
        assert not validator.is_valid({**answer, "ops": [{**op, "locale": "en"}]})
        assert not validator.is_valid({**answer, "ops": [{**op, "ref": "moment:review"}]})
        self.requests.append({"scope": scope, "context_keys": sorted(context), "parameter_names": ["work"]})
        yield json.dumps(answer, ensure_ascii=False)


class InstalledNativeActivityAdvice(InstalledNativeEvolution):
    def __init__(self, base, source, scenario, workflow, projection, staged, ctx):
        from adaos.services.builder.prototype_publications import PrototypePublications

        super().__init__(base, source, scenario, workflow, projection)
        seed = read(staged / "advice-fixture-receipt.json")
        assert seed["schema"] == "adaos.e2e.native_activity_advice_source.v1" and seed["provider_calls"] == 0
        assert seed["fixture_origin"] == "reviewed_model_free_PM_reference" and not seed["external_publication"]
        for key in ("publication_ref", "project_ref", "semantic_digest", "webui_digest"):
            assert seed[key] == projection[key]
        self.expected = seed["expected"]
        self.owner = PrototypePublications(workflow.state_dir)
        self.ctx = ctx
        self.provider = ClosedAdviceProvider()
        self.before_change = self._change()
        self.before_records = self._records(self.owner.load(self.initial_ref))
        self._inspection: dict = {}
        install_isolated_personal_provider(ctx, base, self.provider)

    def configure_dialogue(self):
        from adaos.domain.personalization_access import SubjectRef
        from adaos.sdk.builder import conversation as dialogue
        from adaos.services.ai.conversation_defaults import set_default

        dialogue._root_dialogue = self.forbid_model
        choice = "personal::" + self.provider.model
        selected = set_default(self.ctx, SubjectRef("user", "cw-preview-owner"), choice, subscription_output_accepted=True)
        assert selected["choice_id"] == choice and selected["subscription_output_accepted"] is True

    def _change(self):
        change = self.workflow.prototype_edit_context("scenario", self.scenario, include_intake=True)["change"]
        return {key: value for key, value in change.items() if key != "status"}

    def _records(self, publication):
        from adaos.services.resources.prototype import PrototypeResourceService

        runtime = PrototypeResourceService(state_dir=self.workflow.state_dir)
        return {row["resource_ref"]: runtime.snapshot(row["resource_type"])["records"]
                for row in publication["compiled"]["prototype_resources"]}

    def _moment(self, document):
        return next(row for row in document["layout"]["activity"]["moments"] if row["id"] == self.expected["moment"])

    def _heading(self, compiled):
        from adaos.services.ui_widget_inputs import flatten_widgets

        rows = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
        [heading] = [row for row in flatten_widgets(rows) if row["id"] == self.expected["heading"]]
        return heading["inputs"]

    def receipt(self):
        from adaos.services.builder.publication_edit_basis import canonical_document
        from adaos.services.builder.semantic_graph import SemanticGraphService

        result = super().receipt()
        previous, current = (self.owner.load(ref) for ref in (self.initial_ref, result["publication_ref"]))
        before, after = (canonical_document(item) for item in (previous, current))
        moment = self._moment(after)
        tip = moment["advice"]
        expected = copy.deepcopy(before)
        self._moment(expected)["advice"]["translations"]["ru"] = tip["translations"]["ru"]
        expected.update(brief_ref=after["brief_ref"], brief_digest=after["brief_digest"])
        expected_brief = copy.deepcopy(previous["brief"])
        expected_brief.update(brief_id=current["brief"]["brief_id"], digest=current["brief"]["digest"])
        expected_brief["interface_context"]["layout"] = expected["layout"]
        old_inputs, new_inputs = (self._heading(item["compiled"]) for item in (previous, current))
        expected_inputs = copy.deepcopy(old_inputs)
        expected_inputs["advice_i18n"]["translations"]["ru"] = tip["translations"]["ru"]
        head = result["publication_ref"]
        inspection = None
        if head != self.initial_ref:
            if head not in self._inspection:
                observed = SemanticGraphService(self.workflow).inspect(project_ref=self.project_ref)
                self._inspection[head] = {"status": observed["status"], "write_count": observed.get("write_count"),
                    "design_revision": (observed.get("transaction") or {}).get("design_revision")}
            inspection = self._inspection[head]
        lifecycle = self.workflow.lifecycle_state("scenario", self.scenario)
        return {**result, "oracle": self.expected, "translations": tip["translations"], "inspection": inspection,
                "brief_ref": after["brief_ref"], "brief_digest": after["brief_digest"],
                "same_brief_except_admitted_tip": current["brief"] == expected_brief,
                "same_document_except_admitted_tip": after == expected,
                "same_typed_template_data_and_required_guidance": new_inputs == expected_inputs,
                "same_english_dictionary": (current["compiled"]["locale_dictionaries"]["en"]
                                            == previous["compiled"]["locale_dictionaries"]["en"]),
                "same_change_requirements": self._change() == self.before_change,
                "same_source_scope": previous["seed"].get("source_scope") == current["seed"].get("source_scope"),
                "runtime_records_match_start": self._records(current) == self.before_records,
                "same_automation": lifecycle["automation"] == self.initial["automation"],
                "real_inference_calls": 0, "synthetic_provider_attempts": self.provider.attempts,
                "admitted_model_requests": self.provider.requests}
