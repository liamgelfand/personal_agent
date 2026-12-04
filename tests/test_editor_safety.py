"""Saving from the editor never silently overwrites a change made on disk since the file was read."""

import pytest

from personal_agent.config import Access, Repo
from personal_agent.workspace import FileConflict, Workspace, read_file, write_file


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "a.py").write_bytes(b"one\n")
    return Workspace(Repo(name="r", path=tmp_path, access=Access.WRITE), None, tmp_path, Access.WRITE)


def test_save_with_the_version_read_succeeds_and_returns_the_new_one(ws, tmp_path):
    version = read_file(ws, "a.py")["version"]
    new_version = write_file(ws, "a.py", "two\n", version)
    assert (tmp_path / "a.py").read_bytes() == b"two\n"
    assert new_version != version and read_file(ws, "a.py")["version"] == new_version


def test_save_refuses_when_the_file_changed_on_disk(ws, tmp_path):
    version = read_file(ws, "a.py")["version"]
    (tmp_path / "a.py").write_bytes(b"an agent's edit\n")
    with pytest.raises(FileConflict):
        write_file(ws, "a.py", "mine\n", version)
    assert (tmp_path / "a.py").read_bytes() == b"an agent's edit\n"


def test_save_refuses_when_the_file_was_deleted(ws, tmp_path):
    version = read_file(ws, "a.py")["version"]
    (tmp_path / "a.py").unlink()
    with pytest.raises(FileConflict):
        write_file(ws, "a.py", "mine\n", version)


def test_save_without_a_version_overwrites(ws, tmp_path):
    (tmp_path / "a.py").write_bytes(b"an agent's edit\n")
    write_file(ws, "a.py", "mine\n")
    assert (tmp_path / "a.py").read_bytes() == b"mine\n"


def test_versions_follow_content_not_line_ending_conversion(ws, tmp_path):
    (tmp_path / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    version = read_file(ws, "crlf.txt")["version"]
    new_version = write_file(ws, "crlf.txt", "a\nc\n", version)
    assert (tmp_path / "crlf.txt").read_bytes() == b"a\r\nc\r\n"
    assert read_file(ws, "crlf.txt")["version"] == new_version  # the version of what was written


def test_binary_and_large_files_have_no_version(ws, tmp_path):
    (tmp_path / "b.bin").write_bytes(b"\0\1\2")
    assert read_file(ws, "b.bin")["version"] is None


def test_conflict_is_http_409(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from personal_agent import server, services
    from personal_agent.config import Config
    from personal_agent.store import Store

    (tmp_path / "a.py").write_bytes(b"one\n")
    monkeypatch.setattr(services, "config", Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)]))
    monkeypatch.setattr(services, "store", Store(tmp_path / "t.db"))
    # Not a context manager: the app's startup (task recovery, the file watcher) is not needed here.
    client = TestClient(server.app, base_url="http://127.0.0.1:8765")
    url = "/api/fs/file?repo=r&path=a.py"
    version = client.get(url).json()["version"]
    (tmp_path / "a.py").write_bytes(b"changed\n")

    assert client.put(url, json={"content": "mine\n", "version": version}).status_code == 409
    reply = client.put(url, json={"content": "mine\n", "version": None})
    assert reply.status_code == 200 and reply.json()["version"]
