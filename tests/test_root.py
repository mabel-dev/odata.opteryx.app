"""The bare service URL answers with a landing page, not a 404."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware.platform_mode import UNGATED_PATHS
from app.routes.root import LINKS
from app.routes.root import router


def _client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_browser_gets_html_landing_page():
    response = _client().get("/", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for name, href in LINKS.items():
        if name == "service_document":
            # shown as a copyable address for OData clients, not a link
            assert f'<code id="endpoint">{href}</code>' in response.text
        else:
            assert f'href="{href}"' in response.text


def test_landing_page_loads_nothing_external():
    """Fonts, logo, CSS and JS are inlined: no src= and no stylesheet/script fetches."""
    html = _client().get("/", headers={"Accept": "text/html"}).text
    assert " src=" not in html
    assert 'rel="stylesheet"' not in html
    assert "@import" not in html


def test_client_gets_json_links():
    response = _client().get("/", headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert response.json()["links"] == LINKS


def test_head_is_answered():
    assert _client().head("/").status_code == 200


def test_root_answers_in_every_platform_mode():
    assert "/" in UNGATED_PATHS


def test_llm_guide_is_served_as_markdown():
    response = _client().get(LINKS["llm_guide"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "$top" in response.text


def test_llm_guide_answers_in_every_platform_mode():
    assert LINKS["llm_guide"] in UNGATED_PATHS


def test_llms_txt_is_served_and_points_at_the_guide():
    response = _client().get("/.well-known/llms.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert f"https://odata.opteryx.app{LINKS['llm_guide']}" in response.text


def test_llms_txt_answers_in_every_platform_mode():
    assert "/.well-known/llms.txt" in UNGATED_PATHS
