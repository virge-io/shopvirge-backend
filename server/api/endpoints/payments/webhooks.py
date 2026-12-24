"""Public payment webhooks, one route per (provider, shop).

Unauthenticated by necessity: PSPs call these. Safety comes from each
provider's own verification: Mollie events are confirmed by fetching the
payment back from the Mollie API; Stripe events must carry a valid signature.
Order completion happens here (via ``apply_payment_event``), making the
backend, not the frontend, the authority on whether an order was paid.
"""

from http import HTTPStatus
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request

from server.crud.crud_payment import payment_crud
from server.crud.crud_shop import shop_crud
from server.db import db
from server.payments.base import PaymentProviderNotConfigured, PaymentWebhookInvalid, ShopPaymentSettings
from server.payments.processing import apply_payment_event
from server.payments.registry import get_provider

logger = structlog.get_logger(__name__)

router = APIRouter()


async def _raw_body(request: Request) -> bytes:
    # Read in the event loop so the handler itself can stay sync (threadpool) like every other DB route.
    return await request.body()


@router.post(
    "/{provider_id}/{shop_id}",
    summary="Payment provider webhook",
    description=(
        "Called by the payment provider (Mollie, Stripe) when a payment changes. Verified per provider: "
        "Mollie by fetching the payment back, Stripe by its signature. A `paid` payment completes the order."
    ),
)
def payment_webhook(provider_id: str, shop_id: UUID, request: Request, body: bytes = Depends(_raw_body)) -> dict:
    shop = shop_crud.get(shop_id)
    if not shop:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Shop not found")
    try:
        provider = get_provider(shop, provider_id)
    except PaymentProviderNotConfigured:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Unknown payment provider")

    settings = ShopPaymentSettings.from_shop(shop)
    headers = dict(request.headers)
    db.release_connection()
    try:
        event = provider.handle_webhook(shop=settings, body=body, headers=headers)
    except PaymentWebhookInvalid as e:
        logger.warning("Rejected payment webhook", provider=provider_id, shop_id=str(shop_id), error=str(e))
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail="Invalid webhook")
    except PaymentProviderNotConfigured as e:
        logger.warning("Webhook for unconfigured provider", provider=provider_id, shop_id=str(shop_id), error=str(e))
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail="Provider not configured")

    if event is None:
        # Verified but not something we act on (e.g. an unhandled Stripe event type).
        return {"status": "ignored"}

    payment = payment_crud.get_by_provider_payment_id(shop_id=shop_id, provider_payment_id=event.provider_payment_id)
    if not payment:
        # Unknown payment id: 404 so the PSP retries later; a webhook can outrace our own commit.
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Payment not found")
    if payment.provider != provider.id:
        # Only the provider a payment was made with may report on it.
        logger.warning(
            "Webhook provider does not match the payment",
            provider=provider_id,
            payment_provider=payment.provider,
            payment_id=str(payment.id),
        )
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Payment not found")

    apply_payment_event(payment_id=payment.id, event=event, provider=provider)
    return {"status": "ok"}
