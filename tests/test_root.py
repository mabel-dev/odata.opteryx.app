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
    for href in LINKS.values():
        assert f'href="{href}"' in response.text


def test_client_gets_json_links():
    response = _client().get("/", headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert response.json()["links"] == LINKS


def test_head_is_answered():
    assert _client().head("/").status_code == 200


def test_root_answers_in_every_platform_mode():
    assert "/" in UNGATED_PATHS
