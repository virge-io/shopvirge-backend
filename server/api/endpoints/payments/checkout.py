"""Provider-agnostic checkout payments.

The frontend never talks to a PSP-specific endpoint: it POSTs an order id
here, gets back a :class:`PaymentSessionSchema` telling it what to do
(redirect vs in-page confirmation), and polls the GET endpoint after the
customer returns. Order completion is driven by verified webhooks (or the
poll-time sync fallback), never by the frontend.

Same posture as the legacy ``/stripe/`` routes: the storefront calls these
without credentials, so only pending orders are payable and the amount always
comes from the order.
"""

from http import HTTPStatus
from uuid import UUID

import structlog
from fastapi import APIRouter, HTTPException
from fastapi.param_functions import Body

from server.api.error_handling import raise_status
from server.api.route_helpers import get_or_404
from server.crud.crud_order import order_crud
from server.crud.crud_payment import payment_crud
from server.crud.crud_product import product_crud
from server.crud.crud_shop import shop_crud
from server.db import db
from server.db.models import OrderTable, PaymentTable
from server.payments.base import (
    PaymentProviderError,
    PaymentProviderNotConfigured,
    PaymentRequest,
    PaymentSession,
    PaymentStatus,
    ShopPaymentSettings,
)
from server.payments.processing import apply_payment_event
from server.payments.registry import get_provider
from server.schemas.payment import PaymentCreate, PaymentSessionSchema, PaymentStatusSchema

logger = structlog.get_logger(__name__)

router = APIRouter()


def _payable_order(shop_id: UUID, order_id: UUID) -> OrderTable:
    order = order_crud.get(order_id)
    if not order or order.shop_id != shop_id:
        raise_status(HTTPStatus.NOT_FOUND, f"Order with id {order_id} not found")
    if order.status != "pending":
        raise_status(HTTPStatus.CONFLICT, f"ORDER_NOT_PAYABLE: order status is '{order.status}'")
    if order.total is None or order.total <= 0:
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, f"Order with id {order_id} has no payable total")
    if any(item.get("plan") not in {None, "onetime"} for item in order.order_info):
        raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "Recurring orders must create a subscription")
    return order


def _requires_shipping(order: OrderTable) -> bool:
    products = product_crud.get_many_by_shop_id(order.shop_id, (line["product_id"] for line in order.order_info))
    return any(product.shippable for product in products.values())


def _record_session(payment_id: UUID, order_id: UUID, session: PaymentSession) -> PaymentTable:
    """Store the provider's answer on our attempt, or fold it into the attempt that already owns it.

    Stripe resumes the order's linked PaymentIntent, so a second checkout gets the intent an earlier attempt
    already recorded; that earlier row is the payment. The order lock serializes two overlapping checkouts.
    """
    OrderTable.query.filter(OrderTable.id == order_id).with_for_update().one()
    payment = db.session.get(PaymentTable, payment_id, populate_existing=True)
    existing = payment_crud.get_by_provider_payment_id(
        shop_id=payment.shop_id, provider_payment_id=session.provider_payment_id
    )
    if existing is not None and existing.id != payment.id:
        db.session.delete(payment)
        payment = existing
    else:
        payment.provider_payment_id = session.provider_payment_id
    if payment.status != PaymentStatus.PAID.value:
        payment.status = session.status.value
    payment.raw = session.raw
    db.session.commit()
    return payment


def _end_failed_step() -> None:
    """Close whatever transaction a failed provider step left open (it may hold an order lock).

    Roll back only when the step left writes behind; otherwise commit, which writes nothing.
    """
    session = db.session
    transaction = session.get_transaction()
    partial = transaction is not None and any(getattr(transaction, a, None) for a in ("_new", "_dirty", "_deleted"))
    if not session.is_active or session.new or session.dirty or session.deleted or partial:
        session.rollback()
    else:
        session.commit()


def _discard_attempt(payment_id: UUID, status: PaymentStatus | None) -> None:
    payment = db.session.get(PaymentTable, payment_id, populate_existing=True)
    if payment is None:
        return
    if status is None:
        db.session.delete(payment)
    else:
        payment.status = status.value
    db.session.commit()


@router.post(
    "/",
    response_model=PaymentSessionSchema,
    status_code=HTTPStatus.CREATED,
    summary="Start a checkout payment",
    description=(
        "Start paying a pending one-off order with the shop's payment provider. The amount is the order's "
        "total. Answers with `flow`: `redirect` (send the browser to `redirect_url`, e.g. Mollie) or "
        "`client_confirmation` (confirm in-page with `client_secret` and `publishable_key`, Stripe). "
        "`{payment_id}` in `return_url` is replaced with the new payment's id. Shippable orders need "
        "`shipping_address` when the provider does not collect it (Mollie). The order is completed by the "
        "provider's webhook or by polling `GET /payments/{payment_id}`, never by the client."
    ),
)
def create_payment(shop_id: UUID, data: PaymentCreate = Body(...)) -> PaymentSessionSchema:
    shop = get_or_404(shop_crud.get(shop_id), f"Shop with id {shop_id} not found")
    try:
        provider = get_provider(shop)
    except PaymentProviderNotConfigured as e:
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=str(e))

    # Lock while the address is written, so it cannot race a completion.
    OrderTable.query.filter(OrderTable.id == data.order_id).with_for_update().populate_existing().first()
    order = _payable_order(shop_id, data.order_id)
    if not provider.collects_shipping_address and _requires_shipping(order):
        if data.shipping_address is None:
            raise_status(HTTPStatus.UNPROCESSABLE_ENTITY, "SHIPPING_ADDRESS_REQUIRED")
        order.shipping_address = data.shipping_address.model_dump()
    db.session.commit()

    payment = payment_crud.create_attempt(
        shop_id=shop_id, order_id=order.id, provider=provider.id, amount=order.total, currency="EUR"
    )
    payment_id = payment.id
    order_id = order.id
    settings = ShopPaymentSettings.from_shop(shop)
    request = PaymentRequest(
        payment_id=payment_id,
        order_id=order_id,
        account_id=order.account_id,
        customer_order_id=order.customer_order_id,
        amount=payment.amount,
        currency=payment.currency,
        return_url=data.return_url.replace("{payment_id}", str(payment_id)),
    )
    # Everything the provider needs is in plain values: give the pooled connection back for the PSP call.
    db.release_connection()
    try:
        session = provider.create_payment(shop=settings, request=request)
    except PaymentProviderNotConfigured as e:
        _end_failed_step()
        _discard_attempt(payment_id, None)
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=str(e))
    except HTTPException:
        _end_failed_step()
        _discard_attempt(payment_id, None)
        raise
    except Exception as exc:
        _end_failed_step()
        logger.exception("Payment creation failed at provider", provider=provider.id, payment_id=str(payment_id))
        _discard_attempt(payment_id, PaymentStatus.FAILED)
        raise HTTPException(status_code=HTTPStatus.BAD_GATEWAY, detail="PAYMENT_PROVIDER_ERROR") from exc

    payment = _record_session(payment_id, order_id, session)
    logger.info(
        "Payment started",
        payment_id=str(payment.id),
        order_id=str(order_id),
        shop_id=str(shop_id),
        provider=provider.id,
        provider_payment_id=session.provider_payment_id,
        flow=session.flow,
    )
    return PaymentSessionSchema(
        payment_id=payment.id,
        order_id=order_id,
        provider=provider.id,
        status=payment.status,
        amount=payment.amount,
        currency=payment.currency,
        flow=session.flow,
        redirect_url=session.redirect_url,
        client_secret=session.client_secret,
        publishable_key=session.publishable_key,
    )


@router.get(
    "/{payment_id}",
    response_model=PaymentStatusSchema,
    summary="Get checkout payment status",
    description=(
        "Current status of a payment, freshly synced from the provider while it is not final. Doubles as the "
        "webhook fallback: a `paid` status found here completes the order, exactly as the webhook would. "
        "Poll this from the return page until `status` is `paid`, `failed`, `canceled` or `expired`."
    ),
)
def get_payment(shop_id: UUID, payment_id: UUID) -> PaymentStatusSchema:
    payment = get_or_404(
        payment_crud.get_for_shop(shop_id=shop_id, payment_id=payment_id), f"Payment with id {payment_id} not found"
    )
    order = order_crud.get(payment.order_id)
    status = PaymentStatus(payment.status)
    # A paid payment whose order is still pending (crash between the two commits) is retried too.
    needs_sync = not status.is_terminal or (status == PaymentStatus.PAID and order and order.status == "pending")
    if payment.provider_payment_id and needs_sync:
        shop = shop_crud.get(shop_id)
        provider_payment_id = payment.provider_payment_id
        try:
            provider = get_provider(shop, payment.provider)
            settings = ShopPaymentSettings.from_shop(shop)
            db.release_connection()
            event = provider.get_status(shop=settings, provider_payment_id=provider_payment_id)
            payment = apply_payment_event(payment_id=payment_id, event=event, provider=provider)
        except PaymentProviderError as e:
            _end_failed_step()
            logger.warning("Payment status sync failed", payment_id=str(payment_id), error=str(e))
        except HTTPException:
            raise
        except Exception:
            # Return the stored status rather than failing the poll; the next poll retries.
            _end_failed_step()
            logger.exception("Payment status sync failed", payment_id=str(payment_id))
        payment = db.session.get(PaymentTable, payment_id, populate_existing=True)
        order = db.session.get(OrderTable, payment.order_id, populate_existing=True)

    return PaymentStatusSchema(
        payment_id=payment.id,
        order_id=payment.order_id,
        provider=payment.provider,
        status=payment.status,
        order_status=order.status if order else "unknown",
    )
