from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from adaos.services.applications import journey_observation as journey
from adaos.services.artifact_pipeline import trial_activation
from adaos.services import pending_actions


@pytest.fixture
def active_site_studio(monkeypatch):
    selection = SimpleNamespace(release_digest="sha256:" + "a" * 64, runtime_root_ref="trial:site-1", revision=1)
    monkeypatch.setattr(journey, "_selection", lambda *args: selection)
    monkeypatch.setattr(journey, "current_projection", lambda *args: {"scenario_id": journey.SITE_STUDIO, "generation": "g1"})

    def sample(**changes):
        return journey.SiteStudioObservation.model_validate({
            "observation_id": str(uuid4()),
            "release_digest": selection.release_digest,
            "generation": "g1",
            "client_build": "0.0.516@test",
            "elapsed_ms": 1200,
            "preview_mount_ms": 600,
            "outcome": "verified_preview",
            "projection_cache": "retained",
            "renderer": "published",
            **changes,
        })

    return selection, sample


def test_runtime_evidence_stays_with_its_release_and_creates_one_ticket(tmp_path, active_site_studio):
    selection, sample = active_site_studio
    healthy = sample()
    journey.record_site_studio_observation(tmp_path, "desktop", healthy)
    with pytest.raises(ValueError, match="met the journey requirements"):
        journey.create_site_studio_ticket(tmp_path, "desktop", healthy.observation_id, healthy.client_build)

    failed = sample(outcome="preview_unavailable", failure="client_error", renderer="local")
    observation = journey.record_site_studio_observation(tmp_path, "desktop", failed)
    assert journey.record_site_studio_observation(tmp_path, "desktop", failed) == observation
    ticket = journey.create_site_studio_ticket(tmp_path, "desktop", failed.observation_id, failed.client_build)
    retry = journey.create_site_studio_ticket(tmp_path, "desktop", failed.observation_id, failed.client_build)
    assert ticket["ticket_id"] == retry["ticket_id"] and ticket["status"] == "proposed"
    assert ticket["metadata"]["observation"]["failure"] == "client_error"
    assert journey.read_site_studio_observation(tmp_path, "desktop", "0.0.517@test")["status"] == "stale"
    selection.revision += 1
    assert journey.read_site_studio_observation(tmp_path, "desktop", failed.client_build)["status"] == "stale"
    with pytest.raises(ValueError, match="unavailable for this runtime"):
        journey.create_site_studio_ticket(tmp_path, "desktop", failed.observation_id, failed.client_build)
    with pytest.raises(ValueError, match="projection changed"):
        journey.record_site_studio_observation(tmp_path, "desktop", sample(generation="old"))


@pytest.mark.asyncio
async def test_beta_allowance_is_scoped_to_a_verified_result_and_expires(tmp_path, monkeypatch, active_site_studio):
    selection, sample = active_site_studio
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()
    monkeypatch.setattr(journey, "_trial_expiry", lambda *args: expiry)
    monkeypatch.setattr(trial_activation.TrialActivationStore, "load", lambda *args: {"target": {"webspace_id": "desktop"}})
    actions = {}

    async def publish(**kwargs):
        route = pending_actions._normalize_response_route(response_topic=kwargs.get("response_topic"), ctx=None)
        from adaos.services.pending_action_inventory import validate_legacy_publication

        validate_legacy_publication(kind=kwargs["kind"], response_topic=route["topic"], choices=kwargs["allowed_actions"])
        action_id = kwargs.pop("action_id")
        actions[action_id] = kwargs | {"id": action_id, "status": "pending", "response_route": route}
        return actions[action_id]

    monkeypatch.setattr(pending_actions, "publish_pending_action_async", publish)
    monkeypatch.setattr(pending_actions, "list_pending_actions", lambda **kwargs: {"by_id": actions})
    failed = sample(outcome="preview_unavailable", failure="client_error", elapsed_ms=17000)
    journey.record_site_studio_observation(tmp_path, "desktop", failed)
    with pytest.raises(ValueError, match="successful preview"):
        await journey.request_site_studio_allowance(tmp_path, "desktop", failed.observation_id, failed.client_build)
    with pytest.raises(ValueError, match="verify its required preview"):
        journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)

    slow = sample(elapsed_ms=17000)
    journey.record_site_studio_observation(tmp_path, "desktop", slow)
    request = await journey.request_site_studio_allowance(tmp_path, "desktop", slow.observation_id, slow.client_build)
    action = actions[request["action_id"]]
    assert action["expires_at"] == expiry and action["metadata"]["max_elapsed_ms"] == 17000
    with pytest.raises(ValueError, match="Pending Actions"):
        journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)
    action.update(status="responded", response={"response_action_id": "approve"})
    assert request["action_id"] in journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)
    new_build = sample(elapsed_ms=16000, client_build="0.0.517@test")
    journey.record_site_studio_observation(tmp_path, "desktop", new_build)
    with pytest.raises(ValueError, match="Pending Actions"):
        journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)
    journey.record_site_studio_observation(tmp_path, "desktop", sample(elapsed_ms=18000))
    with pytest.raises(ValueError, match="Pending Actions"):
        journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)
    expiry = 1
    with pytest.raises(ValueError, match="exact Site Studio Trial"):
        journey.site_studio_beta_evidence(tmp_path, "site-1", selection.release_digest)
