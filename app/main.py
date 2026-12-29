from contextlib import asynccontextmanager
import os
import sys

from fastapi import FastAPI
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from opteryx_shared_services.logging import get_logger
from opteryx_shared_services.logging import set_log_name

from opteryx_shared_services.audit import AuditMiddleware
from app import warmup
from app.preflight import preflight
from app.telemetry import instance as instance_telemetry
from app.middleware.compression import CompressionMiddleware
from app.middleware.cors import configure_cors
from app.middleware.platform_mode import PlatformModeMiddleware
from app.routes import router as routes_router
from app.routes.v4.errors import ODataError
from app.routes.v4.errors import generic_exception_handler
from app.routes.v4.errors import http_exception_handler
from app.routes.v4.errors import odata_error_handler
from app.routes.v4.errors import request_validation_exception_handler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../opteryx-core")))
sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../opteryx-catalog"))
)


set_log_name("opteryx.odata")
logger = get_logger()
logger.setLevel(5)

# No default_response_class: nothing that matters is serialized through one.
# Every response with a payload worth the name is already built as bytes and
# returned as a bare Response — query results (read_dataset splices rugo's
# write_jsonl output straight into the body) and both EDMX documents (XML).
# Those bypass the response class entirely: no jsonable_encoder, no render().
# What is left going through it is the service document and /health, which are
# small dicts where the serializer is unmeasurable. ORJSONResponse was carrying
# a deprecation warning and an orjson dependency to accelerate a path that is
# effectively never taken, so both are gone and FastAPI's default stands.


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Prove this instance can serve before it is allowed to accept anything.

    A second line of defence only. `python -m app.preflight` in the Dockerfile
    is what fails a Cloud Run revision; a lifespan that raises can at most kill
    one child of a server that respawns it behind an already-open port. It
    still covers a child respawned long after startup, and running the server
    by hand.

    Deliberately in the lifespan rather than at import: importing this module is
    something tests and tooling do, and it must not require a reachable GCP
    project. Set `HEALTH_DEPENDENCY_CHECKS=false` to run without the probes.
    """
    # Written first, so an instance that fails to start is still seen to have
    # started; its stop then says why. See app/telemetry.py for the reading rule.
    instance_telemetry.started()
    try:
        _start_instance()
    except BaseException as exc:
        instance_telemetry.stopped(reason=f"startup_failed: {type(exc).__name__}")
        raise
    try:
        yield
    finally:
        # Reached after uvicorn's graceful drain on SIGTERM (Cloud Run's
        # scale-down), so a clean stop always writes this line.
        instance_telemetry.stopped()


def _start_instance() -> None:
    preflight.run_startup_checks()
    # `$search` embeds its prompt in this process (opteryx-core RAG design D-10) and the
    # stored vectors are Qwen3's, so embeddings must mean Qwen3 here before any query is
    # planned. Unguarded: without the model (OPTERYX_QWEN3_MODEL_DIR, set by the
    # Dockerfile) or onnxruntime's native library this instance does not start.
    from opteryx.types.vectors.embedding_capability import load_qwen3_capability

    load_qwen3_capability()
    if os.environ.get("WORKER_DIAGNOSTICS") == "1":
        # TEMPORARY - see app/worker_diagnostics.py.
        from app import worker_diagnostics

        worker_diagnostics.start()
    # Last: it plans queries, so the embedding capability must already be registered.
    warmup.start()


service = FastAPI(
    title="Opteryx OData v4 Service",
    lifespan=lifespan,
    servers=[{"url": "https://odata.opteryx.app"}],
)

# Register exception handlers for OData v4 error format
service.add_exception_handler(ODataError, odata_error_handler)
service.add_exception_handler(HTTPException, http_exception_handler)
service.add_exception_handler(RequestValidationError, request_validation_exception_handler)
service.add_exception_handler(Exception, generic_exception_handler)

# Innermost of the middlewares (each add_middleware wraps the ones before it), so
# a maintenance 503 still carries CORS headers a browser client can read and is
# still recorded by the audit middleware.
service.add_middleware(PlatformModeMiddleware)

configure_cors(service)

service.add_middleware(CompressionMiddleware, quality=1, minimum_size=4096)
# Each audit record names the process that served it (app/telemetry.py).
service.add_middleware(AuditMiddleware, extra_fields=instance_telemetry.audit_fields)

# include routes
service.include_router(routes_router)

__all__ = ["service"]
