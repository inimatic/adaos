import base64
from datetime import datetime, timezone
from io import BytesIO
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from adaos.services.storage import cloud_file_mounts
from adaos.services.storage.file_mounts import FileMountError, LocalFileMount, connect_local_mount, load_file_mount


def test_local_mount_lists_and_reads_only_its_connected_directory(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "source"
    root.mkdir()
    (root / "a.txt").write_bytes(b"first source")
    (root / "b.txt").write_bytes(b"second entry")
    (tmp_path / "private.txt").write_bytes(b"outside the mount")

    scope = {"node_id": "node-a", "subnet_id": "home"}
    value = connect_local_mount(state, "files-a", root, **scope)
    assert value == {"resource_ref": "partition:files-a", **scope}
    assert connect_local_mount(state, "files-a", root, **scope) == value
    mount = LocalFileMount.load(state, "files-a", **scope)

    first = mount.list("", limit=1, after=None)
    assert [entry["relative"] for entry in first["items"]] == ["a.txt"]
    second = mount.list("", limit=1, after=first["next_after"])
    assert [entry["relative"] for entry in second["items"]] == ["b.txt"]
    assert second["next_after"] is None
    assert mount.stat("a.txt")["size"] == len(b"first source")
    chunk = mount.read("a.txt", offset=6, limit=6)
    assert base64.b64decode(chunk["data_base64"]) == b"source"
    assert chunk["eof"] is True

    with pytest.raises(FileMountError, match="file_mount_path_invalid"):
        mount.read("../private.txt", offset=0, limit=20)
    with pytest.raises(FileMountError, match="file_mount_unavailable"):
        LocalFileMount.load(state, "files-a", node_id="node-b", subnet_id="home")
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(FileMountError, match="file_mount_already_connected"):
        connect_local_mount(state, "files-a", other, **scope)
    root.rename(tmp_path / "original")
    root.mkdir()
    with pytest.raises(FileMountError, match="file_mount_root_changed"):
        mount.list("", limit=5, after=None)


def test_local_mount_refuses_linked_entries(tmp_path):
    root = tmp_path / "mount"
    root.mkdir()
    other = tmp_path / "private"
    other.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(root / "link"), str(other)],
                       capture_output=True, check=True)
    else:
        (root / "link").symlink_to(other, target_is_directory=True)
    state = tmp_path / "state"
    scope = {"node_id": "node-a", "subnet_id": "home"}
    connect_local_mount(state, "files-a", root, **scope)
    mount = LocalFileMount.load(state, "files-a", **scope)
    assert mount.list("", limit=5, after=None)["items"] == []
    with pytest.raises(FileMountError):
        mount.list("link", limit=5, after=None)


@pytest.mark.parametrize("backend", ["drive", "yandex", "webdav"])
def test_cloud_mount_reuses_the_scoped_file_contract(tmp_path, monkeypatch, backend):
    config = tmp_path / "rclone.conf"
    config.write_text(f"[account]\ntype = {backend}\n", encoding="utf-8")
    executable = tmp_path / "rclone"
    executable.touch()
    monkeypatch.setattr(cloud_file_mounts.shutil, "which", lambda _: str(executable))
    root = "account:Projects"
    mounted_root = "account:" if backend == "drive" else root
    file = {"Name": "Report.txt", "IsDir": False, "Size": 5, "ModTime": "2026-12-29T12:00:00Z", "ID": "report"}
    folder = {"Name": "Projects", "IsDir": True, "ModTime": "2026-12-29T12:00:00Z", "ID": "folder-1"}
    calls = []

    def rclone(observed_executable, observed_config, args, maximum):
        assert observed_executable == executable
        assert observed_config == config
        calls.append(args)
        if args[0] == "listremotes":
            return json.dumps([{"name": "account", "type": backend, "source": "file"}]).encode()
        assert ("--drive-skip-shortcuts" in args) is (backend == "drive")
        args = [arg for arg in args if arg != "--drive-skip-shortcuts"]
        if backend == "drive" and args[-1] != root:
            option = args.index("--drive-root-folder-id")
            assert args[option + 1] == "folder-1"
            del args[option:option + 2]
        if args[0] == "cat":
            address = "account:Report.txt" if backend == "drive" else mounted_root + "/Report.txt"
            assert args == ["cat", "--offset", "2", "--count", "3", "--", address]
            assert maximum == 3
            return b"llo"
        assert args[0] == "lsjson"
        if "--stat" in args:
            return json.dumps(folder if args[-1] in {root, mounted_root} else file).encode()
        assert args[-1] == mounted_root
        return json.dumps([file, {"Name": "Archive", "IsDir": True}]).encode()

    monkeypatch.setattr(cloud_file_mounts, "_rclone", rclone)
    state = tmp_path / "state"
    scope = {"node_id": "node-a", "subnet_id": "home"}
    grant_target = cloud_file_mounts.connect_cloud_mount(
        state, "cloud-reports", config=config, remote="account", backend=backend, root="Projects", **scope,
    )
    assert grant_target == {"resource_ref": "partition:cloud-reports", **scope}
    mount = load_file_mount(state, "cloud-reports", **scope)
    first = mount.list("", limit=1, after=None)
    assert first["items"][0]["kind"] == "directory" and first["next_after"] == "Archive"
    second = mount.list("", limit=1, after=first["next_after"])
    assert second["items"][0]["relative"] == "Report.txt" and second["next_after"] is None
    result = mount.read("Report.txt", offset=2, limit=3)
    assert base64.b64decode(result["data_base64"]) == b"llo" and result["eof"] is True
    count = len(calls)
    with pytest.raises(FileMountError, match="file_mount_path_invalid"):
        mount.stat("../private.txt")
    with pytest.raises(FileMountError, match="file_mount_unavailable"):
        load_file_mount(state, "cloud-reports", node_id="node-a", subnet_id="other")
    assert len(calls) == count


def test_existing_cloud_login_keeps_only_the_selected_provider_credentials(tmp_path, monkeypatch):
    from adaos.services.storage import cloud_connections

    executable = tmp_path / "rclone"
    executable.touch()
    monkeypatch.setattr(cloud_connections.shutil, "which", lambda _: str(executable))
    connections = cloud_connections.CloudConnections(tmp_path / "state")
    authorized = '[disk]\ntype = yandex\ntoken = {"access_token":"test-token"}\nhard_delete = true\n'
    with pytest.raises(FileMountError, match="file_source_existing_config_invalid"):
        connections.adopt("drive", authorized)
    identifier = connections.adopt("yandex", authorized)
    assert connections.accounts("drive") == []
    source = connections.mount("yandex", identifier)
    assert source.remote == "adaos" and source.root == ()
    assert "hard_delete" not in source.config.read_text(encoding="utf-8")
    assert connections.status("yandex", identifier) == {"status": "connected"}


def test_yandex_sign_in_requests_account_selection(tmp_path, monkeypatch):
    from adaos.services.storage import cloud_connections

    connections = cloud_connections.CloudConnections(tmp_path / "state")
    launches = []

    def launch(args, **options):
        launches.append((args, options["env"]))
        return SimpleNamespace()

    monkeypatch.setattr(cloud_connections, "_client_path", lambda: tmp_path / "rclone")
    monkeypatch.setattr(cloud_connections, "_logins", {})
    monkeypatch.setattr(cloud_connections.subprocess, "Popen", launch)
    monkeypatch.setattr(cloud_connections, "Thread", lambda **_: SimpleNamespace(start=lambda: None))

    identifier = connections.start("yandex")["connection_id"]
    args, environment = launches.pop()
    assert args[1:4] == ["authorize", "yandex", "--auth-no-open-browser"]
    assert environment["RCLONE_YANDEX_AUTH_URL"].endswith("force_confirm=yes")
    assert connections.status("yandex", identifier) == {"status": "waiting", "url": None, "reason": None}


def test_yandex_reconnect_keeps_mounts_and_other_accounts_separate(tmp_path, monkeypatch):
    from adaos.services.storage import cloud_connections

    connections = cloud_connections.CloudConnections(tmp_path / "state")
    identities = {"old": ("user-1", "work"), "fresh": ("user-1", "work"), "other": ("user-2", "personal")}
    monkeypatch.setattr(cloud_connections, "_yandex_identity", lambda token: identities[token["access_token"]])
    legacy = '[disk]\ntype = yandex\ntoken = {"access_token":"old"}\n'
    previous, duplicate = sorted((connections.adopt("yandex", legacy), connections.adopt("yandex", legacy)))
    assert connections.accounts("yandex") == [{"id": previous, "label": "work"}]

    def authorize(token: str):
        stdout = BytesIO(b"Paste the following into your remote machine --->\n"
                         + json.dumps({"access_token": token}).encode() + b"\n")
        process = SimpleNamespace(stdout=stdout, wait=lambda: 0, poll=lambda: 0, kill=lambda: None)
        login = cloud_connections._Login(process, connections._path("yandex", "a" * 32))
        cloud_connections._complete_login(login)
        assert login.status == "connected"
        return login.account["connection_id"]

    assert authorize("fresh") == previous
    other = authorize("other")
    assert other != previous
    assert connections.accounts("yandex") == [{"id": other, "label": "personal"}, {"id": previous, "label": "work"}]
    for existing in (previous, duplicate):
        config = cloud_connections._read_connection(connections._path("yandex", existing))
        assert json.loads(config["token"])["access_token"] == "fresh"


def test_source_caption_never_uses_a_node_identifier():
    from adaos.services.storage.file_source_providers import source_display_name

    assert source_display_name("010fd2f4-7337-4978-91fa-bce7c243b2ec") == ""
    assert source_display_name("member-node", "member-node") == ""
    assert source_display_name("stipot3", "member-node") == "stipot3"


def test_file_source_recovers_moving_partition_before_renewal_is_due(monkeypatch):
    from adaos.services.storage.file_sources import FileSources

    clock = datetime(2026, 12, 30, tzinfo=timezone.utc)
    partition = SimpleNamespace(partition_id="files-a", authority_lease_id="authority", status="moving")
    instance = SimpleNamespace(instance_id="provider", group_id="files", activation_id="service", node_id="member",
                               lease_id="membership", status="ready")
    lease = SimpleNamespace(owner_instance_id="provider", status="active", renew_by="2026-12-30T00:01:00+00:00",
                            valid_until="2026-12-30T00:02:00+00:00")
    node = SimpleNamespace(node_id="member", online=True, trust_state="trusted")
    group, activation = object(), object()
    store = SimpleNamespace(get_partition=lambda *_: partition, get_lease=lambda *_: lease,
                            get_instance=lambda *_: instance, get_group=lambda *_: group)
    runtime = SimpleNamespace(store=store, local_node_id="hub", clock=lambda: clock,
                              inventory=SimpleNamespace(list_nodes=lambda *_: [node]),
                              deployment_store=SimpleNamespace(get_activation=lambda *_: activation),
                              renew_authority_leases_for_instance=lambda *_, **__: ())
    sources = FileSources(runtime, subnet_id="subnet")
    watched = []
    restored = []
    monkeypatch.setattr("adaos.services.storage.file_sources._mounts", lambda *_, **__: ([partition], None))
    monkeypatch.setattr(sources, "_observe_provider", lambda *args: watched.append(args))
    monkeypatch.setattr(sources, "_membership", lambda item: item)
    monkeypatch.setattr(sources, "_restore_partition", lambda *args: restored.append(args))

    sources.reconcile()
    assert watched == [(group, activation)]
    assert restored == [(partition, instance)]
    partition.status = "ready"
    sources.reconcile()
    assert len(restored) == 1


@pytest.mark.parametrize("provider", ["drive", "webdav"])
def test_source_picker_projects_only_published_file_mounts(tmp_path, monkeypatch, provider):
    from adaos.sdk.providers import file_mounts as sdk
    from adaos.services.distributed_runtime import store

    expired = "2026-01-01T00:00:00Z"
    future = "2100-01-01T00:00:00Z"
    partition = SimpleNamespace(
        partition_id="archive", dataset_id="files", status="ready", authority_lease_id="authority",
        selector={"kind": "mounted_root", "provider": provider, "label": "Archive", "private_path": "/credentials"},
    )
    instance = SimpleNamespace(lease_id="membership", node_id="member", status="ready", readiness=True)
    filesystem = SimpleNamespace(
        list_partitions=lambda **_: ((partition, SimpleNamespace(
            partition_id="other", dataset_id="other", status="ready", selector={"kind": "other"},
        )), "cursor"),
        get_dataset=lambda _: SimpleNamespace(contract=sdk.FILES_CAPABILITY),
        get_lease=lambda key: SimpleNamespace(
            status="active", valid_until=expired if key == "membership" else future, owner_instance_id="provider",
        ),
        get_instance=lambda _: instance,
    )
    monkeypatch.setattr(store, "DistributedRuntimeStore", lambda **_: filesystem)
    monkeypatch.setattr(sdk, "require_ctx", lambda _: SimpleNamespace(authority_state_dir=tmp_path))
    permissions = []
    monkeypatch.setattr(sdk.access, "require", permissions.append)
    assert sdk.list_sources() == {
        "items": [{"partition_id": "archive", "resource_ref": "partition:archive", "label": "Archive",
                   "provider": provider, "node_id": "member", "available": False}],
        "next_cursor": "cursor",
    }
    assert permissions == ["workspace.read"]
