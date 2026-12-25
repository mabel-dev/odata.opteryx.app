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
from fastapi.responses import Response

router = APIRouter(tags=["service"])

SERVICE_NAME = "Opteryx OData v4 Service"
LINKS = {
    "service_document": "/api/v4",
    "api_reference": "/docs",
    "openapi": "/openapi.json",
    "api_documentation": "https://docs.opteryx.app/docs/reference/api/odata-api",
    "documentation": "https://docs.opteryx.app/docs",
    "syntax_guide": "https://docs.opteryx.app/docs/guides/querying-via-odata",
    "llm_guide": "/LLM_INSTRUCTIONS.md",
    "health": "/health",
}

# The page is a single self-contained file: fonts, logo, CSS and the copy-button
# script are inlined, so it loads nothing from anywhere else.
_HTML = (Path(__file__).parent / "landing.html").read_text(encoding="utf-8")

# The rules an LLM needs to write queries for this service. It lives at the repo
# root (the Dockerfile copies it beside app/); .well-known/llms.txt points here.
_LLM_GUIDE = Path(__file__).resolve().parents[2] / "LLM_INSTRUCTIONS.md"
_LLMS_TXT = Path(__file__).resolve().parents[2] / ".well-known" / "llms.txt"


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def root(request: Request):
    """Say what this service is and link to where to go next."""
    if _wants_html(request):
        return HTMLResponse(_HTML)
    return JSONResponse({"service": SERVICE_NAME, "links": LINKS})


@router.api_route("/LLM_INSTRUCTIONS.md", methods=["GET", "HEAD"], include_in_schema=False)
def llm_guide():
    """Serve the LLM query guide as Markdown, readable in a browser."""
    if not _LLM_GUIDE.is_file():
        return Response("LLM guide not found\n", status_code=404, media_type="text/plain")
    return Response(
        _LLM_GUIDE.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8"
    )


@router.api_route("/.well-known/llms.txt", methods=["GET", "HEAD"], include_in_schema=False)
def llms_txt():
    """Serve the index LLM tools look for, which points at the guide."""
    if not _LLMS_TXT.is_file():
        return Response("llms.txt not found\n", status_code=404, media_type="text/plain")
    return Response(_LLMS_TXT.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8")
