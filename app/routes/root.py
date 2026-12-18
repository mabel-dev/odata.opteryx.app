"""The bare service URL.

Someone who opens https://odata.opteryx.app in a browser, or a client probing the
host, should learn what this is and where to go - not get a 404. A browser gets the
HTML page in landing.html; anything else gets the same links as JSON.

It reads nothing and needs no authentication, so it answers in every platform
mode (see `UNGATED_PATHS` in app.middleware.platform_mode).
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse

router = APIRouter(tags=["service"])

SERVICE_NAME = "Opteryx OData v4 Service"
LINKS = {
    "service_document": "/api/v4",
    "api_reference": "/docs",
    "documentation": "https://docs.opteryx.app",
    "health": "/health",
}

# The page is a single self-contained file: fonts, logo, CSS and the copy-button
# script are inlined, so it loads nothing from anywhere else.
_HTML = (Path(__file__).parent / "landing.html").read_text(encoding="utf-8")


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def root(request: Request):
    """Say what this service is and link to where to go next."""
    if _wants_html(request):
        return HTMLResponse(_HTML)
    return JSONResponse({"service": SERVICE_NAME, "links": LINKS})
