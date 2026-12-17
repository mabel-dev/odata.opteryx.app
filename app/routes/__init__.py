# routes package
from fastapi import APIRouter

from .clickbench import router as clickbench_router
from .health import router as health_router
from .root import router as root_router
from .v4 import interface_router as v4_interface_router
from .v4 import jobs_router as v4_jobs_router
from .v4 import metadata_router as v4_metadata_router
from .v4 import service_document_router as v4_service_document_router

router = APIRouter()
router.include_router(root_router)
router.include_router(health_router)
router.include_router(clickbench_router)
router.include_router(v4_service_document_router)
router.include_router(v4_metadata_router)
# Ahead of the catalog routes, so a `/job/...` path is never read as a workspace.
router.include_router(v4_jobs_router)
router.include_router(v4_interface_router)

__all__ = ["router"]
