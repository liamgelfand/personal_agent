"""Unstaged diffs are editable: they carry the file's version, so saving a reverted hunk is checked."""

import subprocess

from fastapi.testclient import TestClient


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def test_unstaged_diffs_carry_the_file_version_and_staged_ones_do_not(tmp_path, monkeypatch):
    from personal_agent import server, services
    from personal_agent.config import Access, Config, Repo
    from personal_agent.store import Store

    sh(tmp_path, "git", "init", "-q", "-b", "main")
    sh(tmp_path, "git", "config", "user.email", "t@example.com")
    sh(tmp_path, "git", "config", "user.name", "t")
    (tmp_path / "a.py").write_text("one\n")
    sh(tmp_path, "git", "add", ".")
    sh(tmp_path, "git", "commit", "-qm", "init")
    (tmp_path / "a.py").write_text("two\n")
    monkeypatch.setattr(services, "config", Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)]))
    monkeypatch.setattr(services, "store", Store(tmp_path / "t.db"))
    client = TestClient(server.app, base_url="http://127.0.0.1:8765")

    unstaged = client.get("/api/git/diff?repo=r&path=a.py").json()
    assert (unstaged["original"], unstaged["modified"]) == ("one\n", "two\n")
    assert unstaged["version"] == client.get("/api/fs/file?repo=r&path=a.py").json()["version"]
    # A reverted hunk saves with that version, like the editor.
    saved = client.put("/api/fs/file?repo=r&path=a.py", json={"content": "one\n", "version": unstaged["version"]})
    assert saved.status_code == 200 and (tmp_path / "a.py").read_text() == "one\n"
    assert client.get("/api/git/diff?repo=r&path=a.py&staged=true").json()["version"] is None
