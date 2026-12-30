import asyncio
import logging
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api.desktop_access import connection_principal, require_desktop_caller
from adaos.domain.personalization_access import Membership, ScopeRef, SessionKey, SubjectRef
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal, desktop_event_allowed, require_desktop_command
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
from adaos.services.policy.caller import CallerAccessDenied, verified_caller


@pytest.fixture
def authority(tmp_path, monkeypatch):
    import adaos.services.personalization_runtime as runtime
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / 'access.json'), owner=SubjectRef('user', 'owner'))
    policy = DesktopAccessService(access, subnet_id='subnet')
    monkeypatch.setattr(runtime, 'personalization_access_service', lambda _ctx=None: access)
    monkeypatch.setattr(runtime, 'current_user_id', lambda _ctx=None: 'owner')
    monkeypatch.setattr(runtime, 'current_subnet_id', lambda _ctx=None: 'subnet')
    monkeypatch.setenv('ADAOS_TOKEN', 'owner-node-secret')
    from adaos.services.workspaces import index
    monkeypatch.setattr(index, 'get_workspace', lambda target: SimpleNamespace(workspace_id=target))
    monkeypatch.setattr(index, 'observe_workspace_manifest', lambda target: index.WebspaceManifest(target, '', 1))
    monkeypatch.setattr(index, 'workspace_exists', lambda target: True)
    monkeypatch.setattr(index, 'existing_workspace_ids', lambda targets: set(targets))
    return policy


def credential(policy, actor):
    session_id = 'session-' + actor.id
    policy.access.put_session(SessionKey(session_id=session_id, key_id='test', subject=actor, expires_at=time.time() + 3600))
    return policy.issue_credential(DesktopPrincipal(SubjectRef('session', session_id), session_id))['access_token']


def test_catalog_scope_preserves_desktop_policy_semantics(authority):
    from adaos.domain.personalization_access import Grant, GrantConstraint

    policy = authority
    owner = DesktopPrincipal(policy.access.owner)
    user = SubjectRef("user", "catalog-visible")
    session = SubjectRef("session", "catalog-visible-session")
    policy.access.put_session(SessionKey(session_id=session.id, key_id="scope", subject=user,
                                        expires_at=time.time() + 3600))
    caller = DesktopPrincipal(session, session.id)
    candidates = {"a", "b", "c", "d", "other"}
    def parity(expected):
        result = policy.catalog_scope(caller)
        observed = {desktop for desktop in candidates if policy.allowed(caller, desktop)}
        assert observed == expected
        assert (candidates if result is None else set(result) & candidates) == expected
        observation = policy.observe_catalog_policy(caller)
        for target in (*candidates, None):
            assert observation.permits(target, administer=True) == policy.allowed(caller, target, administer=True)
            for capability in ("desktop.rename", "desktop.widgets.pin", "workspace.read"):
                assert observation.permits(target, capability=capability) == policy.allowed(caller, target, capability=capability)

    parity(set())
    policy.share(owner, "a", user)
    parity({"a"})
    policy.access.put_grant(Grant(grant_id="catalog-scoped-subnet", subject=user,
        scope=ScopeRef("subnet", "subnet"), capabilities=("workspace.read",),
        constraints=GrantConstraint(allowed_scopes=(ScopeRef("webspace", "b"), ScopeRef("webspace", "c"))),
        issued_by=policy.access.owner))
    policy.access.put_grant(Grant(grant_id="catalog-foreign-subnet", subject=user,
        scope=ScopeRef("subnet", "foreign"), capabilities=("workspace.read",), issued_by=policy.access.owner))
    policy.share(owner, "d", user, expires_at=time.time() - 1)
    parity({"a", "b", "c"})
    policy.set_allowed_desktops(owner, user, ["a", "c", "d"])
    policy.set_allowed_desktops(owner, session, ["b", "c", "d"])
    parity({"c"})
    policy.set_allowed_desktops(owner, user, None)
    policy.set_allowed_desktops(owner, session, None)
    policy.access.put_membership(Membership(subject=user, scope=ScopeRef("subnet", "subnet"), role="member"))
    parity(candidates)
    assert policy.catalog_scope(caller) is None and policy.catalog_scope(owner) is None


def test_navigation_observes_only_the_current_desktop_and_subnet_records(authority, monkeypatch):
    from adaos.services.desktop_applications import require_desktop_navigation_policy

    owner = DesktopPrincipal(authority.access.owner)
    member = SubjectRef("user", "navigation-member")
    session = SubjectRef("session", "navigation-session")
    authority.access.put_session(SessionKey(session_id=session.id, key_id="paired", subject=member))
    principal = DesktopPrincipal(session, session.id)
    with authority.access.store.batch():
        for room in ("current", *(f"unrelated-{n}" for n in range(50))):
            grant = authority.share(owner, room, member)
            authority.access.put_membership(Membership(subject=member, scope=ScopeRef("webspace", room),
                role="member", grant_id="membership:" + grant["grant_id"]))
    assert len(authority.catalog_scope(principal)) == 51
    native = authority.access.store.active_desktop_access_records
    reads = []

    def observe(*args, **kwargs):
        rows = native(*args, **kwargs)
        reads.append([row["scope"]["id"] for row in rows])
        return rows

    monkeypatch.setattr(authority.access.store, "active_desktop_access_records", observe)
    observed = require_desktop_navigation_policy("current", principal)
    assert observed.subjects == (session, member)
    assert reads == [["current", "current"]]
    with pytest.raises(CallerAccessDenied):
        require_desktop_navigation_policy("unshared", principal, bound=observed)
    assert reads[-1] == []
    authority.access.store.put_desktop_policy(member, "desktop-current-desktop")
    with pytest.raises(CallerAccessDenied):
        require_desktop_navigation_policy("current", principal, bound=observed)


def test_switch_observation_records_actual_ingress_and_handler_phases(authority, monkeypatch):
    from adaos.apps.api import node_api
    from adaos.apps.api.desktop_access import current_switch_ingress_timing
    from adaos.services.scenario import application_switch_observation

    seen = []
    def observe(webspace_id, *, timing_sink, workspace_row):
        assert workspace_row.workspace_id == webspace_id
        seen.append(timing_sink)
        return {"state": "ready", "entries": []}
    monkeypatch.setattr(application_switch_observation, "observe_application_switches", observe)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-switches",
                      node_api.node_yjs_application_switches, dependencies=[Depends(require_desktop_caller)])

    async def unrelated():
        return {"timing_present": current_switch_ingress_timing() is not None}
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/unrelated", unrelated,
                      dependencies=[Depends(require_desktop_caller)])
    headers = {"X-AdaOS-Token": "owner-node-secret"}
    with TestClient(app) as client:
        response = client.get("/api/node/yjs/webspaces/a/application-switches", headers=headers)
        assert response.status_code == 200 and response.json() == {"state": "ready", "entries": []}
        assert client.get("/api/node/yjs/webspaces/a/unrelated", headers=headers).json() == {"timing_present": False}
    assert len(seen) == 1
    phases = seen[0]
    assert {"ingress.authentication.queue", "ingress.authentication.run",
            "ingress.total",
            "ingress.to_handler", "interactive_queue", "access_before", "access_after",
            "authenticated_core_total"} <= phases.keys()
    assert "ingress.attachment.run" not in phases
    assert all(value >= 0 for value in phases.values())
    assert phases["authenticated_core_total"] >= phases["ingress.total"]


@pytest.mark.asyncio
async def test_switch_observation_batches_waiting_owner_reads_before_the_native_snapshot(authority, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from adaos.apps.api import desktop_access, node_api
    from adaos.services.scenario import application_switch_observation
    from adaos.services.workspaces import index

    owner = authority.access.owner
    guest = SubjectRef("user", "switch-batch-guest")
    authority.share(DesktopPrincipal(owner), "a", guest)
    owner_headers = {"X-AdaOS-Token": "owner-node-secret"}
    guest_headers = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    generation = 1
    native_reads: list[int] = []
    manifest_reads: list[str] = []
    first_started = asyncio.Event()
    followers_admitted = asyncio.Event()
    release_first = threading.Event()
    loop = asyncio.get_running_loop()
    admitted = 0

    def observe_manifest(webspace_id):
        manifest_reads.append(webspace_id)
        return index.WebspaceManifest(webspace_id, "", 1)

    def observe(webspace_id, *, timing_sink, workspace_row):
        assert workspace_row.workspace_id == webspace_id == "a"
        cut = generation
        native_reads.append(cut)
        if cut == 1:
            loop.call_soon_threadsafe(first_started.set)
            assert release_first.wait(10)
        return {"state": "ready", "entries": [{"scenario_id": f"owner-{cut}"}]}

    async def record_admission(*args):
        nonlocal admitted
        admitted += 1
        if admitted == 5:
            followers_admitted.set()
        return await batch(*args)

    batch = desktop_access.coalesce_owner_observation
    monkeypatch.setattr(desktop_access, "coalesce_owner_observation", record_admission)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(index, "observe_workspace_manifest", observe_manifest)
    monkeypatch.setattr(application_switch_observation, "observe_application_switches", observe)
    monkeypatch.setattr(application_switch_observation, "observe_delegated_application_switches",
                        lambda *_args, **_kwargs: {"state": "ready", "entries": []})
    app = FastAPI()
    path = "/api/node/yjs/webspaces/a/application-switches"
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-switches",
                      node_api.node_yjs_application_switches, dependencies=[Depends(require_desktop_caller)])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = asyncio.create_task(client.get(path, headers=owner_headers))
        try:
            await asyncio.wait_for(first_started.wait(), 5)
            followers = [asyncio.create_task(client.get(path, headers=owner_headers)) for _ in range(4)]
            paired = await client.get(path, headers=guest_headers)
            assert paired.json() == {"state": "ready", "entries": []}
            await asyncio.wait_for(followers_admitted.wait(), 5)
            assert native_reads == [1]
            assert manifest_reads == ["a", "a"]
            followers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await followers[0]
            generation = 2
        finally:
            release_first.set()
        assert (await first).json()["entries"] == [{"scenario_id": "owner-1"}]
        for response in await asyncio.gather(*followers[1:]):
            assert response.json()["entries"] == [{"scenario_id": "owner-2"}]
        assert native_reads == [1, 2]
        assert manifest_reads == ["a", "a", "a"]
        generation = 3
        assert (await client.get(path, headers=owner_headers)).json()["entries"] == [{"scenario_id": "owner-3"}]
        assert native_reads == [1, 2, 3]
        assert app.state.desktop_owner_observations == {}


@pytest.mark.parametrize("role", ["hub", "member"])
def test_switch_owner_observation_checks_current_and_compatibility_workspaces(authority, monkeypatch, role):
    from adaos.apps.api import node_api
    from adaos.services.workspaces import index
    from adaos.services.yjs import webspace

    addresses = []

    def observe_manifest(workspace_id):
        addresses.append(workspace_id)
        return index.WebspaceManifest("desktop", "", 1) if workspace_id == "desktop" else None

    monkeypatch.setattr(webspace, "_DEFAULT_WEBSPACE_ID", "desktop")
    monkeypatch.setattr(index, "observe_workspace_manifest", observe_manifest)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role=role))
    app = FastAPI()
    app.add_api_route(
        "/api/node/yjs/webspaces/{webspace_id}/application-switches",
        node_api.node_yjs_application_switches, dependencies=[Depends(require_desktop_caller)],
    )
    headers = {"X-AdaOS-Token": "owner-node-secret"}
    with TestClient(app) as client:
        for requested in ("missing", "default"):
            response = client.get(f"/api/node/yjs/webspaces/{requested}/application-switches", headers=headers)
            assert response.status_code == 403
            assert response.json()["detail"] == "desktop_access_denied"
    assert addresses == ["missing", "default"]


@pytest.mark.parametrize("caller", ["paired_owner", "desktop_guest", "rebound_owner", "revoked_owner"])
def test_switch_observation_uses_current_owner_subject(authority, monkeypatch, caller):
    from adaos.apps.api import node_api
    from adaos.services.scenario import application_switch_observation

    owner = authority.access.owner
    guest = SubjectRef("user", "switch-guest")
    authority.share(DesktopPrincipal(owner), "a", guest)
    subject = guest if caller == "desktop_guest" else owner
    headers = {"X-AdaOS-Desktop-Credential": credential(authority, subject)}
    observations = []

    def observe(webspace_id, *, timing_sink, workspace_row):
        observations.append(workspace_row.workspace_id)
        if caller == "rebound_owner":
            authority.access.store.update_session("session-" + owner.id, {"subject": guest.to_dict()})
        elif caller == "revoked_owner":
            authority.access.revoke_session("session-" + owner.id, actor=owner)
        return {"state": "ready", "entries": [{"scenario_id": "owner-visible-scenario"}]}

    monkeypatch.setattr(application_switch_observation, "observe_application_switches", observe)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-switches",
                      node_api.node_yjs_application_switches, dependencies=[Depends(require_desktop_caller)])
    with TestClient(app) as client:
        response = client.get("/api/node/yjs/webspaces/a/application-switches", headers=headers)

    assert observations == ([] if caller == "desktop_guest" else ["a"])
    if caller == "paired_owner":
        assert response.status_code == 200
        assert response.json() == {"state": "ready", "entries": [{"scenario_id": "owner-visible-scenario"}]}
    elif caller == "revoked_owner":
        assert response.status_code == 403
        assert response.json()["detail"] == "desktop_session_inactive"
    else:
        assert response.status_code == 200
        assert response.json()["state"] == "unavailable"
        assert response.json()["reason"] == "visibility_profile_unqualified"
        assert not response.json()["entries"]


def test_paired_runtime_reliability_uses_the_current_workspace_and_caller_scope(authority, monkeypatch):
    from fastapi.responses import JSONResponse
    from adaos.apps.api import node_api
    from adaos.services.workspaces import index

    owner = authority.access.owner
    guest = SubjectRef("user", "reliability-guest")
    authority.share(DesktopPrincipal(owner), "a", guest)
    monkeypatch.setattr(index, "workspace_exists", lambda target: target == "a")
    observed = []
    revoke_after_snapshot = False

    async def beacon(read, **options):
        observed.append((options["webspace_id"], read))
        if revoke_after_snapshot:
            authority.access.revoke_session("session-" + owner.id, actor=owner)
        return JSONResponse({"webspaceId": options["webspace_id"], "available": True})

    monkeypatch.setattr(node_api, "run_reliability_runtime_beacon", beacon)
    app = FastAPI()
    app.include_router(node_api.router, prefix="/api/node")
    endpoint = "/api/node/reliability/runtime"
    owner_headers = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    guest_headers = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    with TestClient(app) as client:
        response = client.get(endpoint, params={"webspace_id": "a"}, headers=owner_headers)
        assert response.status_code == 200 and response.json() == {"webspaceId": "a", "available": True}
        assert client.get(endpoint, params={"webspace_id": "missing"}, headers=owner_headers).status_code == 403
        assert client.get(endpoint, params={"webspace_id": "a"}, headers=guest_headers).status_code == 200
        assert client.get(endpoint, params={"webspace_id": "missing"}, headers=guest_headers).status_code == 403
        assert client.get(endpoint, headers=guest_headers).status_code == 403
        assert client.get("/api/node/reliability/details", params={"webspace_id": "a"}, headers=owner_headers).status_code == 403
        assert client.get(endpoint, params={"webspace_id": "a"}, headers={"X-AdaOS-Token": "owner-node-secret"}).status_code == 200
        revoke_after_snapshot = True
        revoked = client.get(endpoint, params={"webspace_id": "a"}, headers=owner_headers)
        assert revoked.status_code == 403 and revoked.json()["detail"] == "desktop_session_inactive"
    assert observed == [
        ("a", node_api._thin_runtime_reliability_response),
        ("a", node_api._desktop_runtime_reliability_response),
        ("a", node_api._thin_runtime_reliability_response),
        ("a", node_api._thin_runtime_reliability_response),
    ]


def test_addressed_launcher_observation_uses_verified_desktop_ingress(authority, monkeypatch):
    from adaos.apps.api import node_api
    from adaos.services.scenario import application_switch_observation
    seen = []
    digest = "sha256:" + "a"*64
    def observe(room, scenario, expectation, principal):
        seen.append((room, scenario, expectation.application_id, expectation.release_digest, principal.actor.ref()))
        return {"state": "ready"}
    monkeypatch.setattr(application_switch_observation, "observe_application_launcher", observe)
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-launchers/{scenario_id}",
                      node_api.node_yjs_application_launcher_observation,
                      dependencies=[Depends(require_desktop_caller)])
    path = "/api/node/yjs/webspaces/a/application-launchers/editor"
    with TestClient(app) as client:
        params = {"application_id":"editor", "release_digest":digest}
        assert client.get(path, params=params).status_code == 401
        headers = {"X-AdaOS-Token":"owner-node-secret"}
        assert client.get(path, params={**params,"release_digest":"invalid"}, headers=headers).status_code == 400
        assert client.get(path, params=params, headers=headers).json() == {"state":"ready"}
    assert seen == [("a", "editor", "editor", digest, authority.access.owner.ref())]


@pytest.fixture
def client(authority):
    app = FastAPI()
    from adaos.apps.api.node_api import node_yjs_authority_attachment, node_runtime_status
    from adaos.apps.api.auth import require_token
    app.add_api_route("/api/node/yjs/authority-attachment",node_yjs_authority_attachment,methods=["GET"])
    app.add_api_route("/api/node/runtime-status", node_runtime_status, methods=["GET"],
                      dependencies=[Depends(require_token)])
    # Use the production dependency at the production path shape. Handlers
    # have no effect, making failures attributable to admission itself.
    async def accepted(): return {'ok': True}
    from fastapi import Request
    from adaos.apps.api.auth import require_tool_caller
    async def tool_identity(request: Request):
        actor = request.state.adaos_verified_caller
        scope = request.state.adaos_verified_caller_scope
        return {'actor': actor.ref(), 'scope': scope.ref()}
    app.add_api_route('/api/tools/call', tool_identity, methods=['POST'], dependencies=[Depends(require_tool_caller)])
    for suffix, method in [('', 'GET'), ('', 'PATCH'), ('', 'DELETE'), ('/scenario', 'POST'),
                           ('/go-home', 'POST'), ('/reload', 'POST'), ('/reset', 'POST'),
                           ('/restore', 'POST'), ('/set-home', 'POST'), ('/access', 'POST'),
                           ('/access/revoke', 'POST'), ('/desktop', 'PATCH'),
                           ('/builder-materialize/observe', 'POST')]:
        app.add_api_route('/api/node/yjs/webspaces/{webspace_id}' + suffix, accepted,
                          methods=[method], dependencies=[Depends(require_desktop_caller)])
    return TestClient(app)


def test_runtime_status_stays_workspace_bound_and_roster_requires_admin(authority, client, monkeypatch):
    from adaos.services.system_model import runtime_status

    async def read(target, *, include_members):
        return {"ok": True, "node_id": target, "members_requested": include_members}

    monkeypatch.setattr(runtime_status, "read_runtime_status", read)
    owner = authority.access.owner
    guest = SubjectRef("user", "runtime-card-guest")
    authority.share(DesktopPrincipal(owner), "b", guest)
    guest_headers = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    owner_headers = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    path = "/api/node/runtime-status"
    assert client.get(path, headers=guest_headers).status_code == 403
    assert client.get(path + "?webspace_id=a", headers=guest_headers).status_code == 403
    allowed = client.get(path + "?webspace_id=b&target_node_id=member-1", headers=guest_headers)
    assert allowed.status_code == 200 and allowed.json()["node_id"] == "member-1"
    roster = path + "?webspace_id=b&include_members=true"
    assert client.get(roster, headers=guest_headers).status_code == 403
    assert client.get(roster, headers=owner_headers).status_code == 200
    assert client.get(path, headers={"X-AdaOS-Token": "owner-node-secret"}).status_code == 200
    assert client.get(path + "?webspace_id=b&node_id=member-1&target_node_id=hub", headers=owner_headers).status_code == 400
    assert client.get(path).status_code == 401


def test_idle_attachment_policy_pressure_closes_retryably_not_as_revoked(monkeypatch, caplog):
    from adaos.services import runtime_executor
    from adaos.services.desktop_access import watch_desktop_access

    attempts = []
    async def busy(*args, **kwargs):
        attempts.append(True)
        raise runtime_executor.BrowserControlBusy("browser_control_busy")

    monkeypatch.setattr(runtime_executor, "run_runtime_revocation_control", busy)
    closed = []

    async def denied():
        closed.append("denied")

    async def retryable():
        closed.append("busy")

    async def run():
        await asyncio.wait_for(watch_desktop_access(
            DesktopPrincipal(SubjectRef("user", "owner")), "b", denied, close_busy=retryable,
            yws_attempt_id="yws-core-1", client_attempt_id="cyws-browser-1",
        ), timeout=4.5)

    logger = logging.getLogger("adaos.services.desktop_access")
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    with caplog.at_level(logging.INFO, logger=logger.name):
        asyncio.run(run())
    assert closed == ["busy"]
    assert len(attempts) > 1
    observed = next(row for row in caplog.records if row.msg.startswith("yws access observation expired"))
    assert observed.args[2:4] == ("yws-core-1", "cyws-browser-1")
    assert "enqueued" in observed.args[-1]


def test_admitted_attachment_rechecks_transient_busy_without_delaying_explicit_revocation(monkeypatch):
    from adaos.services import desktop_access, runtime_executor

    attempts = []
    closed = []

    async def observe(*args, **kwargs):
        attempts.append(asyncio.current_task())
        if len(attempts) == 1:
            raise runtime_executor.BrowserControlBusy("revocation_control_busy")
        if len(attempts) == 3:
            raise PermissionError("desktop_access_revoked")

    async def denied():
        closed.append("denied")

    async def busy():
        closed.append("busy")

    monkeypatch.setattr(desktop_access, "observe_desktop_access", observe)

    async def run():
        watcher = asyncio.create_task(desktop_access.watch_desktop_access(
            DesktopPrincipal(SubjectRef("user", "owner")), "b", denied, close_busy=busy,
        ))
        await asyncio.wait_for(watcher, timeout=4.5)
        assert attempts == [watcher] * 3

    asyncio.run(run())
    assert closed == ["denied"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_result", ["ok", "recovered_after_timeout", "timeout", "revoked"])
async def test_yws_keeps_frames_paused_until_fresh_access_or_pause_deadline(monkeypatch, retry_result):
    from adaos.services import desktop_access

    access_ready = asyncio.Event()
    access_ready.set()
    recheck_started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    closed = []

    async def observe(*args, deadline, **kwargs):
        calls.append(access_ready.is_set())
        if len(calls) == 1:
            raise TimeoutError()
        recheck_started.set()
        await release.wait()
        if retry_result == "timeout":
            await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
            raise TimeoutError()
        if retry_result == "recovered_after_timeout" and len(calls) == 2:
            raise TimeoutError()
        if retry_result == "revoked":
            raise PermissionError("desktop_access_revoked")
        return False

    async def denied():
        closed.append("denied")

    async def busy():
        closed.append("busy")

    monkeypatch.setattr(desktop_access, "_DESKTOP_ACCESS_OBSERVATION_SECONDS", 0.25)
    monkeypatch.setattr(desktop_access, "_DESKTOP_ACCESS_PAUSE_SECONDS", 0.5)
    monkeypatch.setattr(desktop_access, "_watch_desktop_access_once", observe)
    watcher = asyncio.create_task(desktop_access.watch_desktop_access(
        DesktopPrincipal(SubjectRef("user", "owner")), "b", denied,
        close_busy=busy, yws_attempt_id="yws-core-1", access_ready=access_ready,
    ))
    try:
        await asyncio.wait_for(recheck_started.wait(), 4)
        assert calls == [True, False]
        assert not access_ready.is_set() and not closed
        release.set()
        if retry_result in {"ok", "recovered_after_timeout"}:
            await asyncio.wait_for(access_ready.wait(), 4)
            assert not watcher.done() and not closed
            if retry_result == "recovered_after_timeout":
                assert calls == [True, False, False]
        else:
            await asyncio.wait_for(watcher, 4)
            assert closed == ["busy" if retry_result == "timeout" else "denied"]
            assert not access_ready.is_set()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def test_sidecar_owner_attachment_is_short_lived_and_never_upgrades_a_guest(authority,client,monkeypatch):
    monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES","b")
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED","0")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE","active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED","1")
    owner=authority.access.owner
    owner_token=credential(authority,owner)
    guest=SubjectRef("user","guest")
    authority.share(DesktopPrincipal(owner),"b",guest)
    guest_token=credential(authority,guest)
    path="/api/node/yjs/authority-attachment?webspace_id=b"
    result=client.get(path,headers={"X-AdaOS-Desktop-Credential":owner_token})
    assert result.status_code==200
    assert result.json()["allowed"] is True
    assert time.time()<result.json()["expires_at"]<=time.time()+30
    assert client.get(path,headers={"X-AdaOS-Desktop-Credential":guest_token}).status_code==403
    assert client.get(path,headers={"X-AdaOS-Token":"owner-node-secret"}).status_code==401
    assert client.get(path.replace("=b","=a"),headers={"X-AdaOS-Desktop-Credential":owner_token}).status_code==403


@pytest.mark.parametrize('role', ['owner', 'co_owner', 'admin'])
def test_http_three_administrators_have_same_system_matrix(authority, client, role):
    actor = SubjectRef('user', role)
    authority.access.put_membership(Membership(subject=actor, scope=ScopeRef('subnet', 'subnet'), role=role))
    headers = {'X-AdaOS-Desktop-Credential': credential(authority, actor)}
    for suffix, method in [('', 'PATCH'), ('', 'DELETE'), ('/reload', 'POST'), ('/reset', 'POST'),
                           ('/restore', 'POST'), ('/set-home', 'POST'), ('/access', 'POST'), ('/access/revoke', 'POST'),
                           ('/builder-materialize/observe', 'POST')]:
        assert client.request(method, '/api/node/yjs/webspaces/b' + suffix, headers=headers, json={}).status_code == 200


def test_invitee_cannot_administer_or_address_another_desktop(authority, client):
    actor = SubjectRef('user', 'visitor')
    authority.share(DesktopPrincipal(authority.access.owner), 'b', actor)
    headers = {'X-AdaOS-Desktop-Credential': credential(authority, actor)}
    assert client.get('/api/node/yjs/webspaces/b', headers=headers).status_code == 200
    assert client.get('/api/node/yjs/webspaces/a', headers=headers).status_code == 403
    for suffix, method in [('', 'PATCH'), ('', 'DELETE'), ('/reload', 'POST'), ('/reset', 'POST'),
                           ('/restore', 'POST'), ('/set-home', 'POST'), ('/access', 'POST'), ('/access/revoke', 'POST'),
                           ('/builder-materialize/observe', 'POST')]:
        assert client.request(method, '/api/node/yjs/webspaces/b' + suffix, headers=headers,
                              json={'actor': 'owner', 'role': 'owner'}).status_code == 403
    assert client.post('/api/node/yjs/webspaces/b/scenario', headers=headers, json={}).status_code == 200
    assert client.patch('/api/node/yjs/webspaces/b/desktop', headers=headers, json={}).status_code == 200
    assert client.post('/api/node/yjs/webspaces/b/scenario', headers=headers, json={'set_home': True}).status_code == 403


def test_bad_desktop_credential_never_falls_back_to_owner_node_token(authority, client):
    headers = {'X-AdaOS-Token': 'owner-node-secret', 'X-AdaOS-Desktop-Credential': 'adaos-desktop-v1.fake.secret'}
    assert client.get('/api/node/yjs/webspaces/a', headers=headers).status_code == 403
    headers = {'X-AdaOS-Token': 'owner-node-secret', 'X-AdaOS-Route-Authenticated': '1',
               'X-AdaOS-Route-Principal': 'unverified'}
    assert client.get('/api/node/yjs/webspaces/a', headers=headers).status_code == 401


def test_operation_dashboard_change_reaches_only_the_current_desktop_owner(authority):
    from adaos.services.application_launcher_events import APPLICATION_ACCESS_CHANGED_TOPIC, APPLICATION_CATALOG_CHANGED_TOPICS
    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC
    from adaos.services.desktop_access import desktop_event_message

    owner = DesktopPrincipal(authority.access.owner)
    visitor = DesktopPrincipal(SubjectRef("user", "visitor"))
    authority.share(owner, "b", visitor.actor)
    session = SubjectRef("session", "operation-dashboard-owner")
    authority.access.put_session(SessionKey(session_id=session.id, key_id="paired", subject=owner.actor))
    paired = DesktopPrincipal(session, session.id)
    message = {"kind": APPLICATION_DASHBOARD_CHANGED_TOPIC, "payload": {"application_id": "calendar"}}

    assert desktop_event_allowed(owner, message)
    assert desktop_event_allowed(paired, message)
    assert not desktop_event_allowed(visitor, message)
    access_change = {"kind": APPLICATION_ACCESS_CHANGED_TOPIC, "payload": {
        "application_id": "calendar", "grant_id": "private", "subject_ref": "user:visitor",
    }}
    assert desktop_event_message(paired, access_change) == {
        "kind": APPLICATION_ACCESS_CHANGED_TOPIC, "payload": {"application_id": "calendar"},
    }
    assert desktop_event_message(visitor, access_change) is None
    catalog_hints = [{"kind": kind, "payload": {"application_id": "private"}}
                     for kind in APPLICATION_CATALOG_CHANGED_TOPICS.values()]
    for hint in catalog_hints:
        assert desktop_event_message(paired, hint) == {"kind": hint["kind"], "payload": {}}
        assert desktop_event_message(visitor, hint) is None
    authority.access.revoke_session(session.id, actor=owner.actor)
    assert not desktop_event_allowed(paired, message)
    assert desktop_event_message(paired, access_change) is None
    assert all(desktop_event_message(paired, hint) is None for hint in catalog_hints)


def test_launcher_change_reaches_the_current_subject_without_access_metadata(authority):
    from adaos.services.application_launcher_events import APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC
    from adaos.services.desktop_access import desktop_event_message

    owner = DesktopPrincipal(authority.access.owner)
    visitor = SubjectRef("user", "visitor")
    session = SubjectRef("session", "application-launcher-visitor")
    authority.share(owner, "b", visitor)
    authority.access.put_session(SessionKey(session_id=session.id, key_id="paired", subject=visitor))
    paired = DesktopPrincipal(session, session.id)
    message = {"kind": APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC, "payload": {"subject_ref": visitor.ref()}}

    assert desktop_event_message(paired, message) == {"kind": APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC, "payload": {}}
    alternate = {"type": APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC, "payload": message["payload"]}
    assert desktop_event_message(paired, alternate) == {"type": APPLICATION_LAUNCHER_ACCESS_CHANGED_TOPIC, "payload": {}}
    assert desktop_event_message(owner, message) is None
    assert desktop_event_message(DesktopPrincipal(SubjectRef("user", "unrelated")), message) is None
    assert message["payload"] == {"subject_ref": visitor.ref()}
    authority.access.revoke_session(session.id, actor=owner.actor)
    assert desktop_event_message(paired, message) is None


def test_home_pin_wake_discloses_only_the_verified_owner_attachment(authority, monkeypatch):
    from adaos.services.application_launcher_events import WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC
    from adaos.services.desktop_access import desktop_event_message
    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC
    from adaos.services.workspaces import index

    owner = DesktopPrincipal(authority.access.owner)
    visitor = DesktopPrincipal(SubjectRef("user", "visitor"))
    authority.share(owner, "b", visitor.actor)
    session = SubjectRef("session", "home-pin-owner")
    authority.access.put_session(SessionKey(session_id=session.id, key_id="paired", subject=owner.actor))
    paired = DesktopPrincipal(session, session.id)
    monkeypatch.setattr(index, "workspace_exists", lambda ident: ident == "b")
    kind = WORKSPACE_APPLICATION_PINS_CHANGED_TOPIC
    hint = {"kind": kind, "payload": {"webspace_id": "b", "application_id": "private"}}
    assert desktop_event_message(paired, hint) == {"kind": kind, "payload": {"webspace_id": "b"}}
    assert desktop_event_message(paired, {"kind": kind, "payload": {"webspace_id": "c"}}) is None
    assert desktop_event_message(paired, {"kind": kind}) is None
    assert desktop_event_message(visitor, hint) is None
    dashboard = {"kind": APPLICATION_DASHBOARD_CHANGED_TOPIC, "payload": {
        "webspace_id": "b", "application_id": "calendar", "actor": "private",
    }}
    assert desktop_event_message(paired, dashboard) == {"kind": APPLICATION_DASHBOARD_CHANGED_TOPIC,
        "payload": {"webspace_id": "b", "application_id": "calendar"}}
    assert desktop_event_message(paired, {**dashboard, "payload": {**dashboard["payload"], "webspace_id": "c"}}) is None
    assert desktop_event_message(visitor, dashboard) is None
    authority.access.revoke_session(session.id, actor=owner.actor)
    assert desktop_event_message(paired, hint) is None
    assert desktop_event_message(paired, dashboard) is None


def test_raw_ws_p2p_commands_cannot_wrap_system_events_or_spoof_target(authority):
    visitor = DesktopPrincipal(SubjectRef('user', 'visitor'))
    authority.share(DesktopPrincipal(authority.access.owner), 'b', visitor.actor)
    require_desktop_command('desktop.scenario.set', {'webspace_id': 'b'}, 'a', visitor)
    require_desktop_command('desktop.navigation.set', {'webspace_id': 'b'}, 'a', visitor)
    attacks = [
        ('desktop.webspace.delete', {'webspace_id': 'b', 'role': 'owner'}),
        ('desktop.scenario.set', {'webspace_id': 'b', 'persist_home': True}),
        ('desktop.navigation.set', {'webspace_id': 'a'}),
        ('desktop.webspace.use', {'webspace_id': 'b', 'id': 'a'}),
        ('skill.event.publish', {'webspace_id': 'b', 'event_type': 'desktop.webspace.delete', 'payload': {'id': 'b'}}),
        ('skill.event.publish', {'webspace_id': 'b', 'event_type': 'desktop.scenario.set', 'payload': {'webspace_id': 'a'}}),
        ('skill.event.publish', {'webspace_id': 'b', 'event_type': 'sys.ystore.reset'}),
        ('desktop.scenario.set', {'webspace_id': 'b', '_meta': {'webspace_id': 'a'}}),
    ]
    for kind, payload in attacks:
        with pytest.raises(CallerAccessDenied):
            require_desktop_command(kind, payload, 'b', visitor)
    assert not desktop_event_allowed(visitor, {'kind': 'desktop.changed', 'payload': {'webspace_id': 'a'}})
    assert not desktop_event_allowed(visitor, {'kind': 'node.catalog', 'payload': {'items': [{'id': 'a'}]}})
    assert desktop_event_allowed(visitor, {'kind': 'desktop.changed', 'payload': {'webspace_id': 'b'}})
    from adaos.services.desktop_access import filter_desktop_topics
    assert filter_desktop_topics(visitor, ['webio.stream.a.private', 'webio.yjs.b.shared']) == ['webio.yjs.b.shared']
    assert not desktop_event_allowed(visitor, {'kind': 'webio.stream.a.private', 'payload': {'webspace_id': 'b'}})


def test_one_command_checks_aliases_in_one_fresh_access_transaction(authority, monkeypatch):
    owner = DesktopPrincipal(authority.access.owner)
    visitor = DesktopPrincipal(SubjectRef('user', 'batched-visitor'))
    grant = authority.share(owner, 'b', visitor.actor)
    store = authority.access.store
    original_load = store._committed_facts
    loads = []

    def load():
        loads.append(True)
        return original_load()

    monkeypatch.setattr(store, '_committed_facts', load)
    payload = {'webspace_id': 'b', 'workspace_id': 'b', '_meta': {'webspace_id': 'b'}}
    require_desktop_command('desktop.navigation.set', payload, 'b', visitor)
    assert len(loads) == 1

    # A later command is not entitled to reuse this snapshot or its decision.
    authority.revoke(owner, 'b', grant['grant_id'])
    loads.clear()
    with pytest.raises(CallerAccessDenied):
        require_desktop_command('desktop.navigation.set', payload, 'b', visitor)
    assert len(loads) == 1


def test_registration_workspace_lookup_does_not_hold_access_transaction(authority, monkeypatch):
    from adaos.services.workspaces import index

    owner = DesktopPrincipal(authority.access.owner)
    visited = []

    def workspace_exists(target):
        assert authority.access.store._batch_depth == 0
        visited.append(target)
        return True

    monkeypatch.setattr(index, 'workspace_exists', workspace_exists)
    require_desktop_command('device.register', {'webspace_id': 'b'}, 'b', owner)
    assert visited == ['b']


def test_sdk_catalog_and_system_methods_require_verified_scope(authority, monkeypatch):
    from adaos.sdk.web import webspace
    monkeypatch.setattr(webspace, 'WebspaceService', lambda: SimpleNamespace(list=lambda **_: [SimpleNamespace(id='a'), SimpleNamespace(id='b')]))
    visitor = SubjectRef('user', 'visitor')
    authority.share(DesktopPrincipal(authority.access.owner), 'b', visitor)
    with verified_caller(visitor):
        assert [item.id for item in webspace.webspace_list()] == ['b']
        with pytest.raises(CallerAccessDenied):
            asyncio.run(webspace.webspace_delete('b'))
    with verified_caller(None), pytest.raises(CallerAccessDenied):
        webspace.webspace_list()


def test_idle_attachment_is_closed_after_revocation(authority):
    from adaos.services.desktop_access import watch_desktop_access
    visitor = DesktopPrincipal(SubjectRef('user', 'visitor'))
    owner = DesktopPrincipal(authority.access.owner)
    grant = authority.share(owner, 'b', visitor.actor)
    async def run():
        closed = asyncio.Event()
        async def close(): closed.set()
        watcher = asyncio.create_task(watch_desktop_access(visitor, 'b', close))
        authority.revoke(owner, 'b', grant['grant_id'])
        await asyncio.wait_for(closed.wait(), 3)
        await watcher
    asyncio.run(run())


def test_public_desktop_claim_cannot_reuse_an_existing_privileged_session(authority, monkeypatch):
    from adaos.apps.api import personalization
    privileged = credential(authority, authority.access.owner)
    previous = authority.access.store.get_session('session-owner')
    invite = authority.invite(DesktopPrincipal(authority.access.owner), 'b', max_sessions=3)
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    body = personalization.InviteClaimRequest(subject_kind='user', subject_id='owner',
                                               session_id='session-owner', device_id='claimed-device')
    result = personalization.claim_invite(invite['invite_id'], body, ctx=SimpleNamespace())
    assert result['session_id'] != 'session-owner'
    assert authority.access.store.get_session('session-owner') == previous
    assert authority.authenticate(privileged).actor.id == 'session-owner'
    participant = authority.authenticate(result['desktop_credential']['access_token'])
    assert participant.actor.kind == 'session'
    authority.require(participant, 'b')
    assert not authority.allowed(participant, 'a')
    assert not authority.allowed(participant, 'b', administer=True)


@pytest.mark.parametrize('kind', ['device_pairing_link', 'admin_recovery_link'])
def test_device_invite_returns_new_authenticated_session_and_revocation_cuts_it(authority, monkeypatch, kind):
    from adaos.apps.api import personalization
    previous_token = credential(authority, authority.access.owner)
    previous = authority.access.store.get_session('session-owner')
    args = dict(invite_id='browser-invite', subject=authority.access.owner,
                scope=ScopeRef('subnet', 'subnet'), issued_by=authority.access.owner,
                expires_at=time.time() + 600)
    if kind == 'device_pairing_link':
        authority.access.create_device_pairing_link(**args, role='admin')
    else:
        authority.access.create_admin_recovery_link(**args, recovery_id='recover-browser')
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    monkeypatch.setattr(personalization, '_sync_browser_device_link', lambda *args, **kwargs: None)
    result = personalization.claim_invite('browser-invite', personalization.InviteClaimRequest(
        subject_id='owner', session_id='session-owner', device_id='new-browser'), ctx=SimpleNamespace())

    assert result['session_id'] != 'session-owner'
    assert result['device_id'] == 'new-browser'
    assert authority.access.store.get_session('session-owner') == previous
    assert authority.authenticate(previous_token).session_id == 'session-owner'
    principal = authority.authenticate(result['desktop_credential']['access_token'])
    assert principal.session_id == result['session_id']
    assert authority.access.store.get_session(principal.session_id)['subject'] == {'kind': 'user', 'id': 'owner'}
    authority.require(principal, 'b', administer=True)
    authority.access.revoke_device('new-browser', actor=authority.access.owner)
    with pytest.raises(CallerAccessDenied):
        authority.authenticate(result['desktop_credential']['access_token'])


def test_pairing_credential_preserves_existing_member_rights_despite_invite_display_role(authority, monkeypatch):
    from adaos.apps.api import personalization
    subject = SubjectRef('user', 'member')
    authority.access.put_membership(Membership(subject=subject, scope=ScopeRef('subnet', 'subnet'), role='member'))
    authority.access.create_device_pairing_link(invite_id='member-browser', subject=subject,
        scope=ScopeRef('subnet', 'subnet'), role='admin', issued_by=authority.access.owner,
        expires_at=time.time() + 600)
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    monkeypatch.setattr(personalization, '_sync_browser_device_link', lambda *args, **kwargs: None)
    result = personalization.claim_invite('member-browser', personalization.InviteClaimRequest(
        subject_id='member', device_id='member-device'), ctx=SimpleNamespace())
    principal = authority.authenticate(result['desktop_credential']['access_token'])
    authority.require(principal, 'b')
    assert not authority.allowed(principal, 'b', administer=True)


def test_device_claim_rolls_back_when_authentication_cannot_be_issued(authority, monkeypatch):
    from adaos.apps.api import personalization
    authority.access.create_device_pairing_link(invite_id='atomic-browser', subject=authority.access.owner,
        scope=ScopeRef('subnet', 'subnet'), role='admin', issued_by=authority.access.owner,
        expires_at=time.time() + 600)
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    def fail(*args, **kwargs): raise RuntimeError('credential storage unavailable')
    monkeypatch.setattr(DesktopAccessService, 'issue_credential', fail)
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        personalization.claim_invite('atomic-browser', personalization.InviteClaimRequest(
            subject_id='owner', device_id='atomic-device'), ctx=SimpleNamespace())
    assert authority.access.store.get_invite('atomic-browser')['status'] == 'pending'
    assert authority.access.store.get_device_key('atomic-device') is None


@pytest.mark.parametrize('kind', ['device_pairing_link','admin_recovery_link'])
def test_lost_claim_response_replays_only_to_the_original_browser(authority, monkeypatch, kind):
    from adaos.apps.api import personalization
    from fastapi import HTTPException
    args=dict(invite_id='retry-browser',subject=authority.access.owner,scope=ScopeRef('subnet','subnet'),
              issued_by=authority.access.owner,expires_at=time.time()+600)
    if kind=='device_pairing_link':authority.access.create_device_pairing_link(**args,role='admin')
    else:authority.access.create_admin_recovery_link(**args,recovery_id='retry-recovery')
    monkeypatch.setattr(personalization,'_access',lambda _:authority.access)
    monkeypatch.setattr(personalization,'_sync_browser_device_link',lambda *args,**kwargs:None)
    body=personalization.InviteClaimRequest(subject_id='owner',device_id='retry-device',claim_secret='a'*43)
    first=personalization.claim_invite('retry-browser',body,ctx=SimpleNamespace())
    repeated=personalization.claim_invite('retry-browser',body,ctx=SimpleNamespace())
    assert repeated['session_id']==first['session_id']
    assert repeated['desktop_credential']==first['desktop_credential']
    assert authority.access.store.get_invite('retry-browser')['claim_count']==1
    assert '_browser_claim' not in repeated['invite']
    assert 'desktop_credential' not in repeated['session']
    with pytest.raises(HTTPException):
        personalization.claim_invite('retry-browser',body.model_copy(update={'claim_secret':'b'*43}),ctx=SimpleNamespace())
    with pytest.raises(HTTPException):
        personalization.claim_invite('retry-browser',body.model_copy(update={'claim_secret':None}),ctx=SimpleNamespace())
    authority.access.revoke_device('retry-device',actor=authority.access.owner)
    with pytest.raises(HTTPException):
        personalization.claim_invite('retry-browser',body,ctx=SimpleNamespace())


def test_profile_header_uses_verified_session_identity_and_cannot_read_owner_cache(authority, monkeypatch):
    from adaos.apps.api import personalization
    from adaos.services.agent_context import get_ctx
    from adaos.services.user.profile import UserProfileService
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    monkeypatch.setattr(UserProfileService, 'current_user_id', lambda _: 'owner')
    profile = UserProfileService(get_ctx(), access=authority.access)
    monkeypatch.setattr(personalization, '_profile', lambda _: profile)
    owner_header = {'display_name': 'Private Owner', 'avatar_ref': '/private-owner-avatar'}
    monkeypatch.setattr(personalization.personalization_runtime, 'current_user_header_settings', lambda _: dict(owner_header))
    authority.access.put_membership(Membership(subject=SubjectRef('user','member'), scope=ScopeRef('subnet','subnet'), role='member'))
    profile.update_profile({'display_name':'Actual Member'}, user_id='member', actor=SubjectRef('user','member'))
    app = FastAPI();app.include_router(personalization.router,prefix='/api');browser=TestClient(app)
    bearer = credential(authority, SubjectRef('user','member'))
    response = browser.get('/api/personalization/current-user/header-settings', headers={
        'X-AdaOS-Desktop-Credential':bearer,'X-AdaOS-Token':'owner-node-secret'})
    assert response.status_code == 200
    settings = response.json()['settings']
    assert settings['display_name'] == 'Actual Member'
    assert settings.get('avatar_ref') != '/private-owner-avatar'
    assert settings['role_status']['value'] == 'member'
    assert settings['identity_source'] == 'authenticated_session'
    authority.access.revoke_session('session-member', actor=authority.access.owner)
    assert browser.get('/api/personalization/current-user/header-settings', headers={
        'X-AdaOS-Desktop-Credential':bearer,'X-AdaOS-Token':'owner-node-secret'}).status_code == 401


def test_guest_header_has_no_owner_profile_and_bad_bearer_never_falls_back(authority, monkeypatch):
    from adaos.apps.api import personalization
    monkeypatch.setattr(personalization, '_access', lambda _: authority.access)
    def private(*args): raise AssertionError('owner profile must not be read')
    monkeypatch.setattr(personalization.personalization_runtime, 'current_user_header_settings', private)
    app=FastAPI();app.include_router(personalization.router,prefix='/api');browser=TestClient(app)
    guest = SubjectRef('session','guest')
    authority.access.put_session(SessionKey(session_id='guest',key_id='guest',subject=guest,expires_at=time.time()+600))
    token=authority.issue_credential(DesktopPrincipal(guest,'guest'))['access_token']
    response=browser.get('/api/personalization/current-user/header-settings',headers={'X-AdaOS-Desktop-Credential':token})
    assert response.status_code == 200
    assert response.json()['settings']['display_name'] == 'Guest'
    assert response.json()['settings']['role_status']['value'] == 'guest'
    assert browser.get('/api/personalization/current-user/header-settings', headers={
        'X-AdaOS-Desktop-Credential':'adaos-desktop-v1.invalid','X-AdaOS-Token':'owner-node-secret'}).status_code == 401


def test_deleted_desktop_cannot_be_recreated_by_reattaching_with_an_old_grant(authority, monkeypatch):
    from adaos.services.workspaces import index
    visitor = DesktopPrincipal(SubjectRef('user', 'visitor'))
    authority.share(DesktopPrincipal(authority.access.owner), 'b', visitor.actor)
    authority.require_attachment(visitor, 'b')
    monkeypatch.setattr(index, 'workspace_exists', lambda _: False)
    with pytest.raises(CallerAccessDenied):
        authority.require_attachment(visitor, 'b')
    with pytest.raises(CallerAccessDenied):
        require_desktop_command('device.register', {'webspace_id':'b'}, 'b', visitor)


def test_desktop_tool_transport_keeps_named_scope_and_never_becomes_owner(authority, client):
    visitor = SubjectRef('user', 'visitor')
    authority.share(DesktopPrincipal(authority.access.owner), 'b', visitor)
    token = credential(authority, visitor)
    headers = {'X-AdaOS-Token': 'owner-node-secret', 'X-AdaOS-Desktop-Credential': token}
    result = client.post('/api/tools/call', headers=headers,
                         json={'tool': 'application:read', 'context': {'webspace_id': 'b'}})
    assert result.status_code == 200
    assert result.json() == {'actor': 'session:session-visitor', 'scope': 'webspace:b'}
    for body in [{}, {'context': {'webspace_id': 'a'}},
                 {'context': {'webspace_id': 'b'}, 'arguments': {'webspace_id': 'a'}}]:
        assert client.post('/api/tools/call', headers=headers, json=body).status_code == 403
    authority.access.revoke_session('session-visitor', actor=authority.access.owner)
    assert client.post('/api/tools/call', headers=headers,
                       json={'context': {'webspace_id': 'b'}}).status_code == 403


def test_sdk_implicit_address_uses_verified_invocation_desktop(authority):
    from adaos.services.desktop_access import resolve_sdk_desktop
    visitor = SubjectRef('user', 'visitor')
    authority.share(DesktopPrincipal(authority.access.owner), 'b', visitor)
    with verified_caller(visitor, ScopeRef('webspace', 'b')):
        assert resolve_sdk_desktop() == 'b'
        with pytest.raises(CallerAccessDenied):
            resolve_sdk_desktop('a')

def test_exact_decision_observation_route_rechecks_desktop_and_interaction_authority(authority):
    import json
    from adaos.apps.api import node_api
    from adaos.services.agent_context import get_ctx
    from adaos.services import conversation_interactions as interactions
    from adaos.services.pending_action_projection import project_pending_action_from_store, task_review_reference

    get_ctx().config = SimpleNamespace(node_id="owner-node",subnet_id="subnet",token="owner-node-secret")
    owner=authority.access.owner
    guest=SubjectRef("user","guest")
    authority.share(DesktopPrincipal(owner),"desktop",guest)
    guest_headers={"X-AdaOS-Desktop-Credential":credential(authority,guest)}
    owner_headers={"X-AdaOS-Token":"owner-node-secret"}
    interaction=interactions.create_interaction(interaction_id="interaction.http.exact",conversation_id="conversation.http.exact",
        owner="skill:fixture",prompt="Owner review?",input_spec={"kind":"choice","choices":[{"value":"ok","label":"OK"}]},
        actions=[{"action_id":"ok","label":"OK","value":"ok","command":"fixture.ok","risk":"read",
                  "confirmation_required":False,"principal_scope":[owner.ref()]}],
        metadata={"reply_webspace_id":"desktop"})
    interactions.negotiate_presentation(interaction,interactions.standard_capability_profile("web"))
    address=task_review_reference(project_pending_action_from_store(interaction["interaction_id"],principal={"actor_id":owner.ref()}))["address"]
    app=FastAPI()
    app.include_router(node_api.router,prefix="/api/node")
    path="/api/node/yjs/webspaces/desktop/conversation/decision-observation"
    params={"node_id":"owner-node","address":json.dumps(address)}
    with TestClient(app) as client:
        observed=client.get(path,params=params,headers=owner_headers)
        assert observed.status_code==200 and observed.headers["cache-control"]=="private, no-store"
        assert observed.json()["next_action"]["address"]==address
        owner_session={"X-AdaOS-Desktop-Credential":credential(authority,owner)}
        assert client.get(path,params=params,headers=owner_session).json()==observed.json()
        question_params = {**params, "include_question": "true"}
        described = client.get(path, params=question_params, headers=owner_session).json()
        assert described["task"]["message"] == "Owner review?"
        assert described["next_action"] == observed.json()["next_action"]
        assert client.get(path, params=question_params, headers=guest_headers).status_code == 404
        assert client.get(path,params=params,headers=guest_headers).status_code==404
        assert client.get(path,params=params).status_code==401
        assert client.get(path,params={**params,"node_id":"wrong"},headers=owner_headers).status_code==404
        assert client.get(path.replace("/desktop/","/other/"),params=params,headers=owner_headers).status_code==404
        assert client.get(path,params={**params,"address":'{"a":1,"a":2}'},headers=owner_headers).status_code==404
        assert client.get(path,params=params,headers={**owner_headers,"X-AdaOS-Route-Authenticated":"1",
            "X-AdaOS-Route-Principal":"unverified"}).status_code==401


def test_exact_preview_observation_route_rechecks_source_admin_target_and_exact_owner(authority,monkeypatch):
    import copy,json
    from adaos.apps.api import node_api
    from adaos.services.agent_context import get_ctx
    from adaos.services.builder.workbench import BuilderWorkbenchService

    get_ctx().config=SimpleNamespace(node_id="owner-node",subnet_id="subnet",token="owner-node-secret")
    owner=authority.access.owner
    guest=SubjectRef("user","guest")
    authority.share(DesktopPrincipal(owner),"desktop",guest)
    guest_headers={"X-AdaOS-Desktop-Credential":credential(authority,guest)}
    owner_headers={"X-AdaOS-Token":"owner-node-secret"}
    address={"schema":"adaos.ui.workspace_preview.v1","status":"ready","source_webspace_id":"desktop","operation_id":"preview-original",
        "destination":{"schema":"adaos.navigation.destination.v1","intent":"webspace.open","zone":"lo","subnet_id":"subnet",
                       "webspace_id":"desktop-dev","space_kind":"development","expected_scenario_id":"translation",
                       "expected_revision":"002","expected_ui_digest":"sha256:"+"a"*64,"preview_stage":"prototype"}}
    live={"address":copy.deepcopy(address)}
    monkeypatch.setattr(BuilderWorkbenchService,"from_context",classmethod(lambda cls:cls()))
    monkeypatch.setattr(BuilderWorkbenchService,"preview_inspection",lambda self,source,scenario:copy.deepcopy(live["address"]))
    app=FastAPI()
    app.include_router(node_api.router,prefix="/api/node")
    route="/api/node/yjs/webspaces/desktop/builder/preview-observation"
    params={"address":json.dumps(address),"node_id":"owner-node"}
    with TestClient(app) as client:
        response=client.get(route,params=params,headers=owner_headers)
        assert response.status_code==200 and response.json()==address
        assert response.headers["cache-control"]=="private, no-store"
        owner_session={"X-AdaOS-Desktop-Credential":credential(authority,owner)}
        assert client.get(route,params=params,headers=owner_session).json()==address
        assert client.get(route,params=params,headers=guest_headers).status_code==403
        assert client.get(route,params=params).status_code==401
        assert client.get(route,params={**params,"node_id":"other"},headers=owner_headers).status_code==404
        live["address"]["destination"]["expected_revision"]="003"
        response=client.get(route,params=params,headers=owner_headers)
        assert response.json()=={"schema":"adaos.ui.workspace_preview.v1","source_webspace_id":"desktop","status":"stale"}
        assert "destination" not in response.json()
        assert client.get(route,params={**params,"address":json.dumps({**address,"url":"https://example.invalid"})},headers=owner_headers).status_code==404
