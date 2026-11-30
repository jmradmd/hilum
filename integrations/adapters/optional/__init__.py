"""Optional standards-based adapters for the adapters gateway."""

from fastapi import APIRouter, FastAPI

from . import fhircast, hl7v2, iid, subscriptions
from .hl7v2 import mllp_lifespan

__all__ = ["create_optional_app", "get_routers", "mllp_lifespan"]


def get_routers() -> tuple[APIRouter, ...]:
    return hl7v2.router, subscriptions.router, fhircast.router, iid.router


def create_optional_app() -> FastAPI:
    app = FastAPI(title="Optional adapters", lifespan=mllp_lifespan)
    for router in get_routers():
        app.include_router(router)
    return app
