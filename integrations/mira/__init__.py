"""Controlled-access MIRA ingestion for the adapters gateway."""

from fastapi import APIRouter

from .ingest import router

__all__ = ["get_router", "router"]


def get_router() -> APIRouter:
    return router
