import pytest

from adaos.sdk.root.management import set_llm_concurrency


def test_scheduling_operator_is_the_verified_private_owner(monkeypatch):
    from types import SimpleNamespace
    from adaos.sdk.root.management import require_operator
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import verified_invocation
    monkeypatch.setattr("adaos.services.agent_context.get_ctx", lambda: SimpleNamespace(settings=SimpleNamespace(owner_id="alice")))
    for who in (None, SubjectRef("user", "bob"), SubjectRef("session", "alice")):
        with verified_caller(who), pytest.raises(PermissionError):
            require_operator()
    with verified_caller(SubjectRef("user", "alice")):
        require_operator()
        with verified_invocation(request_id="q", idempotency_key="q", webspace_id="w", conversation_actor_id="user:alice"):
            with pytest.raises(PermissionError):
                require_operator()


class OperatorClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, path, *, json):
        self.calls.append((method, path, json))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_concurrency_uses_supplied_operator_transport_and_returns_confirmed_snapshot():
    saved = {"available": True, "concurrency": 3, "active": 4, "queued": 2}
    client = OperatorClient({"ok": True, "llm_scheduling": saved})
    assert set_llm_concurrency(3, client=client) == saved
    assert client.calls == [("POST", "/v1/root_mgmnt/llm/scheduling", {"concurrency": 3})]


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "5"])
def test_invalid_limit_skips_request(value):
    client = OperatorClient(None)
    with pytest.raises(ValueError):
        set_llm_concurrency(value, client=client)
    assert client.calls == []


@pytest.mark.parametrize("saved", [None, {}, {"available": False, "concurrency": 1},
                                  {"available": True, "concurrency": 5}, {"available": True, "concurrency": True}])
def test_incomplete_or_stale_response_is_not_a_success(saved):
    with pytest.raises(ValueError, match="confirm"):
        set_llm_concurrency(1, client=OperatorClient({"ok": True, "llm_scheduling": saved}))


def test_root_denial_preserves_authorization_error():
    with pytest.raises(PermissionError):
        set_llm_concurrency(3, client=OperatorClient(PermissionError("forbidden")))
