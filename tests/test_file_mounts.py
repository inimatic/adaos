import base64
import json
import os
import subprocess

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


@pytest.mark.parametrize("backend", ["drive", "yandex"])
def test_cloud_mount_reuses_the_scoped_file_contract(tmp_path, monkeypatch, backend):
    config = tmp_path / "rclone.conf"
    config.write_text(f"[account]\ntype = {backend}\n", encoding="utf-8")
    root = "account:Projects"
    file = {"Name": "Report.txt", "IsDir": False, "Size": 5, "ModTime": "2026-12-29T12:00:00Z", "ID": "report"}
    folder = {"Name": "Projects", "IsDir": True, "ModTime": "2026-12-29T12:00:00Z"}
    calls = []

    def rclone(observed_config, args, maximum):
        assert observed_config == config
        calls.append(args)
        if args[0] == "listremotes":
            return json.dumps([{"name": "account", "type": backend, "source": "file"}]).encode()
        assert ("--drive-skip-shortcuts" in args) is (backend == "drive")
        args = [arg for arg in args if arg != "--drive-skip-shortcuts"]
        if args[0] == "cat":
            assert args == ["cat", "--offset", "2", "--count", "3", "--", root + "/Report.txt"]
            assert maximum == 3
            return b"llo"
        assert args[0] == "lsjson"
        if "--stat" in args:
            return json.dumps(folder if args[-1] == root else file).encode()
        assert args[-1] == root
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
