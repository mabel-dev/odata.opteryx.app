"""The bare service URL.

Someone who opens https://odata.opteryx.app in a browser, or a client probing the
host, should learn what this is and where to go - not get a 404. A browser gets a
small HTML page; anything else gets the same links as JSON.

It reads nothing and needs no authentication, so it answers in every platform
mode (see `UNGATED_PATHS` in app.middleware.platform_mode).
"""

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

_HTML = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Opteryx OData</title>
<style>
:root {{ color-scheme: light dark; --fg: #1a1a1a; --muted: #5f5f5f; --bg: #ffffff; --link: #0b5fff; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --fg: #e8e8e8; --muted: #a0a0a0; --bg: #141414; --link: #7aa7ff; }}
}}
body {{ margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ max-width: 40rem; margin: 4rem auto; padding: 0 16px; }}
h1 {{ font-size: 1.5rem; margin: 0 0 .5rem; }}
p {{ color: var(--muted); margin: 0 0 1.5rem; }}
ul {{ padding: 0; list-style: none; }}
li {{ margin: .5rem 0; }}
a {{ color: var(--link); }}
code {{ font-size: .9em; }}
</style>
</head>
<body>
<main>
<h1>{SERVICE_NAME}</h1>
<p>Query Opteryx datasets over OData v4 from Excel, Power BI, Tableau or any HTTP client.</p>
<ul>
<li><a href="{LINKS["documentation"]}">Documentation</a> &mdash; connecting tools and writing queries</li>
<li><a href="{LINKS["api_reference"]}">API reference</a> &mdash; every endpoint, try it in the browser</li>
<li><a href="{LINKS["service_document"]}">Service document</a> &mdash; <code>/api/v4</code>, the entry point for OData clients (sign-in required)</li>
<li><a href="{LINKS["health"]}">Service health</a></li>
</ul>
</main>
</body>
</html>
"""


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def root(request: Request):
    """Say what this service is and link to where to go next."""
    if _wants_html(request):
        return HTMLResponse(_HTML)
    return JSONResponse({"service": SERVICE_NAME, "links": LINKS})
