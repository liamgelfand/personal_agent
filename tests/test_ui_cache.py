"""After an update, the app window must load the new UI rather than a cached old one."""

from fastapi.testclient import TestClient


def test_the_page_is_revalidated_but_api_responses_are_untouched():
    from personal_agent import server

    client = TestClient(server.app, base_url="http://127.0.0.1:8765")
    # The header is set whether or not the UI is built (without a build, "/" is a 404).
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/index.html").headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/api/admin").headers

