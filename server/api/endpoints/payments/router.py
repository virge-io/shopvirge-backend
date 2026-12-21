"""Routers exposed by the ``payments`` package, composed from its modules."""

from fastapi import APIRouter

from server.api.endpoints.payments import checkout, webhooks

# shop_public tier (relative to /shops/{shop_id})
shop_public_router = APIRouter()
shop_public_router.include_router(checkout.router, prefix="/payments", tags=["payments"])

# public tier
public_router = APIRouter()
public_router.include_router(webhooks.router, prefix="/webhooks/payments", tags=["payments"])

__all__ = ["public_router", "shop_public_router"]
