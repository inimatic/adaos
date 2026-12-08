import multiprocessing
import threading
import time
from types import SimpleNamespace

import pytest

from cryptography.fernet import Fernet

from adaos.services.ai.chatgpt import AccountError
from adaos.services.ai.provider_rejection import retry_at
from adaos.services.ai.service import AIService, RESOURCE_REF


class Provider:
    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.reject = None

    def binding_ref(self):
        return "registered-account"

    def status(self):
        return {"binding_ref": self.binding_ref(), "plan_enabled": True}

    def stream(self, model, inputs, instructions, cancelled, **options):
        self.calls.append(inputs[0]["content"])
        while not self.gate.wait(.01):
            if cancelled.is_set():
                return
        if self.reject:
            raise AccountError("provider refused", provider_rejection=self.reject)
        yield "ok"


def submit(service, key):
    return service.submit("user:alice", "skill:chat", key, {
        "resource_ref": RESOURCE_REF, "expected_binding": "registered-account", "model": "chosen",
        "inputs": [{"role": "user", "content": "private text " + key}]})


def settled(service, job_id):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        result = service.job("user:alice", "skill:chat", job_id)
        if result["status"] in {"completed", "failed", "cancelled", "interrupted"}:
            return result
        time.sleep(.025)
    raise AssertionError("personal job did not settle")


def fill_then_wait(directory, key, ready):
    provider = Provider()
    provider.gate.clear()
    service = AIService(directory, "user:alice", provider=provider, queue_cipher=Fernet(key))
    ids = [submit(service, str(i))["job_id"] for i in range(5)]
    ready.send(ids)
    ready.close()
    threading.Event().wait(45)


def test_process_loss_recovers_only_the_unsubmitted_encrypted_personal_input(tmp_path):
    context = multiprocessing.get_context("spawn")
    key = Fernet.generate_key()
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=fill_then_wait, args=(tmp_path, key, child))
    process.start()
    try:
        assert parent.poll(30)
        ids = parent.recv()
    finally:
        process.terminate()
        process.join(10)
        parent.close()
        child.close()
    assert not process.is_alive()
    provider = Provider()
    started = AIService(tmp_path, "user:alice", provider=provider, queue_cipher=Fernet(key))
    assert all(settled(started, job)["status"] == "interrupted" for job in ids[:4])
    assert settled(started, ids[-1])["output_text"] == "ok"
    assert submit(started, "4")["job_id"] == ids[-1]
    assert provider.calls == ["private text 4"]


def test_queued_cancel_is_idempotent_and_does_not_consume_a_slot(tmp_path):
    provider = Provider()
    service = AIService(tmp_path, "user:alice", provider=provider)
    provider.gate.clear()
    try:
        ids = [submit(service, str(i))["job_id"] for i in range(4)]
        waiting = submit(service, "waiting")
        assert waiting["status"] == "queued"
        with service.store.db() as db:
            data = db.execute("SELECT envelope FROM waiting_inputs WHERE id=?", (waiting["job_id"],)).fetchone()[0]
            assert b"private text" not in data
        assert service.cancel("user:alice", "skill:chat", waiting["job_id"])["status"] == "cancelled"
        assert submit(service, "waiting")["status"] == "cancelled"
    finally:
        provider.gate.set()
    assert all(settled(service, job)["status"] == "completed" for job in ids)
    assert len(provider.calls) == 4


def test_confirmed_exhaustion_holds_only_this_binding_until_reset_or_owner_check(tmp_path):
    provider = Provider()
    service = AIService(tmp_path, "user:alice", provider=provider)
    provider.reject = {"kind": "quota", "code":"subscription_sharing_usage_limit_exceeded", "http_status":429, "before_output":True}
    assert settled(service, submit(service, "one")["job_id"])["status"] == "failed"
    assert service.status("user:alice")["provider_window"] == {"state":"exhausted", "retry_at":None}
    provider.reject=None
    queued = submit(service, "two")
    assert queued["status"] == "queued" and queued["wait_reason"] == "provider"
    assert len(provider.calls) == 1
    service.store.clear_provider_window("different-account")
    service._pump()
    assert len(provider.calls) == 1
    service.store.clear_provider_window(provider.binding_ref())
    service._pump()
    assert settled(service, queued["job_id"])["status"] == "completed"
    assert len(provider.calls) == 2


def test_explicit_503_retries_are_bounded_on_the_same_request_and_account(tmp_path):
    provider = Provider()
    service = AIService(tmp_path, "user:alice", provider=provider)
    provider.reject = {"kind":"provider_unavailable", "http_status":503, "before_output":True, "retry_at":time.time()-.1}
    job = submit(service, "limited")
    assert settled(service, job["job_id"])["status"] == "failed"
    assert len(provider.calls) == 3 and len(set(provider.calls)) == 1
    assert service.status("user:alice")["provider_window"] is None
    assert submit(service, "limited")["job_id"] == job["job_id"]


def test_untrusted_or_missing_retry_time_stays_unknown():
    assert retry_at(None, now=1000) is None
    assert retry_at("sometime tomorrow", now=1000) is None
    assert retry_at("9000000000000", now=1000) is None
    assert retry_at("17", now=1000) == 1017


def test_drain_finishes_active_work_and_a_new_service_dispatches_waiting_input_once(tmp_path, monkeypatch):
    from adaos.services import runtime_lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "_STATE", lifecycle.RuntimeLifecycleState())
    provider = Provider()
    provider.gate.clear()
    key = Fernet.generate_key()
    service = AIService(tmp_path, "user:alice", provider=provider, queue_cipher=Fernet(key))
    ids = [submit(service, str(number))["job_id"] for number in range(5)]
    try:
        deadline = time.monotonic() + 8
        while len(provider.calls) < 4 and time.monotonic() < deadline:
            time.sleep(.02)
        assert len(provider.calls) == 4
        lifecycle.request_drain(reason="test")
        with pytest.raises((AccountError, ValueError), match="drain"):
            submit(service, "new")
        provider.gate.set()
        assert lifecycle.wait_for_runtime_work(8)
        assert all(settled(service, job)["status"] == "completed" for job in ids[:4])
        assert service.job("user:alice", "skill:chat", ids[-1])["status"] == "queued"
    finally:
        provider.gate.set()
        if service.timer:
            service.timer.cancel()
    monkeypatch.setattr(lifecycle, "_STATE", lifecycle.RuntimeLifecycleState())
    recovered = AIService(tmp_path, "user:alice", provider=provider, queue_cipher=Fernet(key))
    assert settled(recovered, ids[-1])["status"] == "completed"
    assert len(provider.calls) == 5


def test_subscription_read_binds_identity_and_projects_only_the_authorized_fields(monkeypatch, tmp_path):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.sdk import subscriptions
    from adaos.services import agent_context, economic_policy, personalization_runtime
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import verified_invocation

    headers = []
    stats = dict(active=2, queued=1, plan_delayed_requests_7d=1, plan_wait_ms_7d=4000)
    class Root:
        def request(self, method, path, **kwargs):
            assert (method, path) == ("GET", "/v1/hub/economic/inference-queue")
            headers.append(kwargs["headers"])
            return {"status": "ready", "scope": "subscription", "my": {**stats, "global_slots": 5,
                    "requests": [{"id": "j-1", "status": "queued", "wait_reason": "subscription", "subnet_id": "private"},
                                 {"id": "bad", "status": []}]}, "subscription": {**stats, "concurrency": 3},
                    "peers": ["secret"], "root_health": "private"}
    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace())
    monkeypatch.setattr(personalization_runtime, "current_user_id", lambda _: "alice")
    monkeypatch.setattr(economic_policy, "_economic_authority_base_dir", lambda: tmp_path)
    monkeypatch.setattr(economic_policy, "_load_config_best_effort", lambda _: SimpleNamespace(subnet_id="subnet-1"))
    monkeypatch.setattr(economic_policy, "_economic_root_http_client", lambda *a, **k: Root())
    read = subscriptions.get_inference_queue_snapshot
    assert read()["status"] == "unavailable"
    for who, scope in [("bob", "personal"), ("alice", "subscription")]:
        with verified_caller(SubjectRef("user", who)):
            result = read()
            from adaos.sdk.llm.llm_client import _identity_headers
            monkeypatch.delenv("ADAOS_SUBNET_ID", raising=False)
            actual = _identity_headers(SimpleNamespace(), SimpleNamespace(subnet_id="subnet-1"))
            assert actual["X-AdaOS-Inference-Viewer"] == headers[-1]["X-AdaOS-Inference-Viewer"]
            assert headers[-1]["X-AdaOS-Inference-Scope"] == scope
            assert result["scope"] == scope and result["status"] == "ready"
            assert (result["subscription"] is None) == (scope == "personal")
            assert result["my"] == {**stats, "requests": [{"id": "j-1", "status": "queued", "wait_reason": "subscription"}]}
            with verified_invocation(request_id="r", idempotency_key="r", webspace_id="desk", conversation_actor_id="transport:group"):
                assert read()["status"] == "unavailable"
    assert len(headers) == 2 and headers[0]["X-AdaOS-Inference-Viewer"] != headers[1]["X-AdaOS-Inference-Viewer"]
