"""Adapters HTTP gateway and optional Wave 2 extension lifecycle."""
import inspect
from contextlib import asynccontextmanager
from importlib import import_module, util

from fastapi import APIRouter, FastAPI

from integrations.adapters.cds_smart import router
from integrations.wintehr.smart import LaunchStore


def _plugin(name):
    return import_module(name) if util.find_spec(name) is not None else None


async def _call(hook, **available):
    params = inspect.signature(hook).parameters
    result = hook(**{key: value for key, value in available.items() if key in params})
    return await result if inspect.isawaitable(result) else result


@asynccontextmanager
async def _mllp(module, app):
    if hasattr(module, "mllp_lifespan"):
        async with module.mllp_lifespan(app):
            yield
    elif hasattr(module, "start_mllp_server"):
        server = await _call(module.start_mllp_server, app=app, host="0.0.0.0", port=2575)
        try:
            yield
        finally:
            if hasattr(module, "stop_mllp_server"):
                await _call(module.stop_mllp_server, app=app, server=server)
            else:
                server.close()
                await server.wait_closed()
    else:
        yield


def create_app():
    optional = _plugin("integrations.adapters.optional")
    mira = _plugin("integrations.mira")

    @asynccontextmanager
    async def lifespan(app):
        async with _mllp(optional, app):
            yield

    app = FastAPI(title="Adapters gateway", version="1.1.0", lifespan=lifespan)
    app.state.launches = LaunchStore()
    app.include_router(router)
    mounted = []
    for module, exports in [(optional, ("get_routers", "routers", "router")),
                            (mira, ("get_router", "router"))]:
        for attr in exports:
            if hasattr(module, attr):
                routers = getattr(module, attr)
                if attr.startswith("get_"):
                    routers = routers()
                for item in [routers] if isinstance(routers, APIRouter) else routers:
                    app.include_router(item)
                    if module.__name__ not in mounted:
                        mounted.append(module.__name__)
                break

    @app.get("/health")
    @app.get("/healthz")
    async def health():
        return {"ok": True, "service": "adapters-gateway", "contract_version": "1.1.0",
                "optional_routers": mounted}

    return app


app = create_app()
