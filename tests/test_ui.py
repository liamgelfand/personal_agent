"""The built UI actually renders: no blank window, no uncaught errors, every main area present.

Needs a built UI (frontend/dist) and Edge, Chrome or Chromium; without them these tests skip, except
in CI, where PA_REQUIRE_UI_CHECK=1 makes a missing prerequisite a failure.
"""

import asyncio
import http.server
import os
import sys
import threading
from functools import partial

import pytest

from personal_agent import uicheck
from personal_agent.config import PROJECT_ROOT


def require(condition: bool, reason: str) -> None:
    if condition:
        return
    if os.environ.get("PA_REQUIRE_UI_CHECK") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture
def browser():
    try:
        return uicheck.find_browser()
    except uicheck.BrowserNotFound as exc:
        require(False, str(exc))


@pytest.fixture
def static_site(tmp_path):
    """Serves tmp_path over HTTP; yields a function giving the URL of a file in it."""
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield lambda name: f"http://127.0.0.1:{server.server_address[1]}/{name}"
    server.shutdown()


def test_the_app_renders_every_panel_without_errors(browser):
    require((PROJECT_ROOT / "frontend" / "dist" / "index.html").is_file(), "the UI is not built")
    result = asyncio.run(uicheck.check_app(sys.executable, PROJECT_ROOT))
    assert result.ok, str(result)


def test_the_checker_catches_a_page_that_crashes(browser, tmp_path, static_site):
    (tmp_path / "broken.html").write_text(
        "<div id='root'></div><script>throw new Error('boom at startup')</script>")
    (tmp_path / "good.html").write_text("<div id='root'><main class='app'>Hello</main></div>")

    broken = asyncio.run(uicheck.check_page(static_site("broken.html"), settle_s=0.5))
    assert not broken.ok and not broken.rendered
    assert any("boom at startup" in e for e in broken.errors)

    good = asyncio.run(uicheck.check_page(static_site("good.html"), expect=(".app", ".missing"), settle_s=0.5))
    assert good.rendered and good.errors == [] and good.missing == [".missing"]
    assert "missing .missing" in str(good)
