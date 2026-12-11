"""Read evidence for an installed Builder's ordinary Web chat edit.

No edit intake or decision is simulated. This stand registers an existing
synthetic scenario as a private publisher draft and prevents inference.
"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path


class InstalledNativeEvolution:
    def __init__(self, base: Path, source: Path, scenario: str, workflow, projection):
        self.base = base
        self.source = source.resolve()
        self.scenario = scenario
        self.workflow = workflow
        self.project_ref = "scenario:" + scenario
        self.initial_ref = projection["publication_ref"]
        self.initial = self.workflow.lifecycle_state("scenario", scenario)
        self.source_digest = self._source_snapshot()
        self.model_attempts = 0
        self.topic: dict = {}
        assert self.source.is_relative_to(base) and Path(workflow.state_dir).resolve().is_relative_to(base)
        assert self.initial["prototype"]["head_revision"] == projection["revision"]
        assert not (self.source / "semantic.webui.json").exists()

    def _source_snapshot(self):
        return {file.relative_to(self.source).as_posix(): sha256(file.read_bytes()).hexdigest()
                for file in sorted(self.source.rglob("*")) if file.is_file()}

    def forbid_model(self, *args, **kwargs):
        self.model_attempts += 1
        raise AssertionError("Isolated native evolution does not admit any new model request")

    def configure_dialogue(self):
        from adaos.sdk.builder import conversation as dialogue

        # Fail closed even if an ambiguous or unexpected turn regresses to the
        # conversational model route. No credentials/model adapter are seeded.
        dialogue._dialog_model = self.forbid_model

    def register(self, *, preview: str, title: str):
        from adaos.domain.personalization_access import ScopeRef, SubjectRef
        from adaos.sdk import conversation
        from adaos.sdk.builder import applications
        from adaos.sdk.developer import compositions
        from adaos.services.policy.caller import verified_caller

        self.configure_dialogue()
        actor = SubjectRef("user", "cw-preview-owner")
        with verified_caller(actor, ScopeRef("skill", "builder_skill")):
            compositions.create_for_existing_component(self.scenario, kind="scenario", component_id=self.scenario,
                title=title, description="Isolated publisher draft; retained independently generated Prototype", actor=actor.ref())
            created = applications.create_application(self.scenario, title=title, summary="Isolated native edit witness",
                visibility="private", source_webspace_id="desktop", actor_ref=actor.ref(),
                subnet_ref=applications.publisher_context()["publisher_ref"], capability="applications.develop",
                expected_revision=0, idempotency_key="isolated-native-evolution-register")
            assert created["decision_receipt"]["selected_project_ref"] == "project:" + self.scenario, created
            assert created["result"]["application"]["visibility"] == "private"
            self.topic = conversation.ensure_builder_topic(webspace_id="desktop", scenario_id=self.scenario,
                dev_webspace_id=preview, project_id=self.scenario, title=title,
                meta={"artifact_kind": "scenario", "artifact_id": self.scenario, "context_ref": self.project_ref})
        assert self.topic.get("conversation_id") and self.topic.get("thread_id") == "prompt-project:" + self.project_ref
        assert self._source_snapshot() == self.source_digest
        return {"topic": self.topic, "application_id": self.scenario, "private": True,
                "initial_ref": self.initial_ref, "model_attempts": self.model_attempts}

    def source_evidence(self, admission):
        from adaos.services import conversation_store
        from adaos.services.builder.semantic_graph import _read

        source_id = _read(admission)["source_request"]["source_message_id"]
        message = conversation_store.get_message(source_id)
        assert message is not None, "Review must originate in the ordinary durable chat"
        return {**{key: message.get(key) for key in ("id", "text", "thread_id", "webspace_id")}, "role": message["from"]}

    def receipt(self):
        from adaos.services import conversation_store
        from adaos.services.builder.prototype_publications import PrototypePublications
        from adaos.services.builder.semantic_admission import SemanticAdmissionService
        from adaos.services.builder.semantic_graph import SemanticGraphService
        from adaos.services.builder.semantic_options import OWNER
        from adaos.services.resources.prototype import PrototypeResourceService

        service = SemanticAdmissionService(SemanticGraphService(self.workflow))
        rows = []
        # Sample each dispatch first. Returning only completed events lets the
        # browser safely poll an old head while an edit is still in progress.
        for interaction in conversation_store.list_interactions(conversation_id=self.topic["conversation_id"], limit=20):
            meta = interaction.get("metadata") or {}
            if interaction["owner"] != OWNER or meta.get("project_ref") != self.project_ref:
                continue
            response_id = meta.get("latest_response_id")
            dispatch = conversation_store.get_interaction_dispatch(response_id=response_id) if response_id else None
            response = conversation_store.get_interaction_response(response_id) if response_id else None
            _, admission = service._location(self.project_ref, meta["admission_id"])
            rows.append({"interaction_id": interaction["interaction_id"], "status": interaction["status"],
                "source": self.source_evidence(admission),
                "dispatch": ({**{key: dispatch.get(key) for key in ("status", "attempt_count", "outcome")},
                              "actor_id": (response or {}).get("actor_id")}
                             if dispatch else None),
                "review": service.read_option_review(project_ref=self.project_ref, admission_id=meta["admission_id"],
                    option_set_id=meta["option_set_id"])})
        current = self.workflow.lifecycle_state("scenario", self.scenario)
        head = current["prototype"]["publication_ref"]
        owner = PrototypePublications(self.workflow.state_dir)
        runtime = PrototypeResourceService(state_dir=self.workflow.state_dir)
        applied, previous = owner.load(head), owner.load(self.initial_ref)

        def records(publication):
            return {item["resource_ref"]: runtime.snapshot(item["resource_type"])["records"]
                    for item in publication["compiled"]["prototype_resources"]}

        return {"revision": current["prototype"]["head_revision"], "generation": current["generation"],
                "initial_generation": self.initial["generation"], "publication_ref": head, "initial_ref": self.initial_ref,
                "semantic_digest": applied["compiled"]["semantic_digest"], "artifact_digest": applied["webui_digest"],
                "same_runtime_records": records(applied) == records(previous),
                "same_source_tree": self._source_snapshot() == self.source_digest,
                "same_brief_and_scope": applied["brief"] == previous["brief"] and applied["seed"].get("source_scope") == previous["seed"].get("source_scope"),
                "lineage": [entry["publication_ref"] for entry in owner.lineage(head, project_ref=self.project_ref)],
                "stable": current["prototype"]["stable"], "automation_status": current["automation"]["status"],
                "same_delivery": current["delivery"] == self.initial["delivery"],
                "locale_titles": {view["id"]: view["title"] for view in applied["document"]["views"]},
                "provider_attempts": self.model_attempts, "decisions": rows}
