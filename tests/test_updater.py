"""The self-updater fast-forwards to the newest main and restarts, or undoes a version that fails its check."""

import subprocess
from types import SimpleNamespace

import pytest

from personal_agent import updater as updater_mod
from personal_agent.uicheck import PageCheck


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def app(tmp_path, monkeypatch):
    origin, app, other = tmp_path / "origin.git", tmp_path / "app", tmp_path / "other"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    for clone in (app, other):
        sh(tmp_path, "git", "clone", "-q", str(origin), str(clone))
        sh(clone, "git", "config", "user.email", "t@example.com")
        sh(clone, "git", "config", "user.name", "t")
    (app / "a.txt").write_text("v1\n")
    sh(app, "git", "add", ".")
    sh(app, "git", "commit", "-qm", "v1")
    sh(app, "git", "push", "-q", "origin", "main")
    sh(other, "git", "pull", "-q", "origin", "main")
    (other / "a.txt").write_text("v2\n")
    sh(other, "git", "commit", "-qam", "v2")
    sh(other, "git", "push", "-q", "origin", "main")

    monkeypatch.setattr(updater_mod, "PROJECT_ROOT", app)
    monkeypatch.setattr(updater_mod, "FRONTEND", app / "frontend")
    restarts = []

    async def restart():
        restarts.append(True)

    async def publish(event):
        pass

    admin = SimpleNamespace(supervised=True, update=None, restart=restart, bus=SimpleNamespace(publish=publish),
                            status=lambda: {})
    updater = updater_mod.Updater(SimpleNamespace(update_check_minutes=5), admin, busy=lambda: False)
    return SimpleNamespace(updater=updater, admin=admin, app=app, restarts=restarts)


async def test_a_new_main_that_renders_is_pulled_and_restarted_into(app, monkeypatch):
    async def renders(python, project):
        return PageCheck(rendered=True)

    monkeypatch.setattr(updater_mod.uicheck, "check_app", renders)
    await app.updater.check()
    assert (app.app / "a.txt").read_text() == "v2\n" and app.restarts == [True]
    assert app.admin.update["state"] == "restarting"


async def test_a_new_main_that_fails_its_check_is_undone(app, monkeypatch):
    async def blank(python, project):
        return PageCheck(errors=["React error #185"])

    monkeypatch.setattr(updater_mod.uicheck, "check_app", blank)
    await app.updater.check()
    assert (app.app / "a.txt").read_text() == "v1\n" and app.restarts == []
    assert app.admin.update["state"] == "failed" and "#185" in app.admin.update["error"]
    await app.updater.check()  # the failed version is not tried again
    assert (app.app / "a.txt").read_text() == "v1\n"


async def test_no_update_over_local_changes(app):
    (app.app / "a.txt").write_text("my edit\n")
    await app.updater.check()
    assert app.restarts == [] and (app.app / "a.txt").read_text() == "my edit\n"
