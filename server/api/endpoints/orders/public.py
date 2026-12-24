from datetime import datetime
from http import HTTPStatus
from typing import List
from uuid import UUID

import stripe
import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.param_functions import Body
from sqlalchemy.orm import selectinload

from server.api.endpoints.orders.common import attach_names, mark_completed, order_updated, quote_order
from server.api.error_handling import raise_status
from server.api.route_helpers import get_or_404
from server.api.utils import is_ip_allowed, validate_uuid4
from server.crud.crud_account import account_crud
from server.crud.crud_order import order_crud
from server.crud.crud_product import as_uuid, product_crud
from server.crud.crud_shop import shop_crud
from server.db import db
from server.db.models import Account, OrderTable
from server.schemas.account import AccountCreate
from server.schemas.order import (
    OrderCreate,
    OrderCreated,
    OrderPersisted,
    OrderQuote,
    OrderQuoteRequest,
    OrderSchema,
    OrderStatusUpdate,
    OrderUpdated,
)
from server.security import Principal, optional_principal
from server.services import stripe_client
from server.services.order_lifecycle import deduct_stock, notify_order_complete, stock_tracking_enabled
from server.services.order_payment import OrderPaymentMismatch, fetch_payment_intent, verified_shipping_address
from server.services.stripe_client import StripeNotConfigured

logger = structlog.get_logger(__name__)

router = APIRouter()


@router.get(
    "/{id}",
    response_model=OrderSchema,
    summary="Get order",
    description="Retrieve a single order by its UUID, including line items, account name, and shop name.",
)
def get_by_id(id: UUID) -> OrderTable:
    order = get_or_404(order_crud.get(id), f"Order with id {id} not found")
    attach_names([order])
    return order


@router.get(
    "/check/{ids}",
    response_model=List[OrderCreated],
    summary="Check order statuses",
    description="Retrieve the status and totals of up to 10 orders by passing a comma-separated list of UUIDs. All orders must belong to the same shop. Used by the checkout confirmation page.",
)
def check(
    ids: str,
) -> List[OrderCreated]:
    id_list = ids.split(",")

    # Validate input
    for index, id in enumerate(id_list):
        if not validate_uuid4(id):
            raise_status(HTTPStatus.BAD_REQUEST, f"ID {index + 1} is not valid")

    if len(id_list) > 10:
        raise_status(HTTPStatus.BAD_REQUEST, "Max 10 orders")

    # Build response: one query for every id (accounts batched), in the order the ids were given
    orders = OrderTable.query.options(selectinload(OrderTable.account)).filter(OrderTable.id.in_(id_list)).all()
    by_id = {str(order.id): order for order in orders}
    items = [by_id[id] for id in id_list if id in by_id]
    items_with_schema = []

    for item in items:
        if item.shop_id != items[0].shop_id:
            raise_status(HTTPStatus.BAD_REQUEST, "All ID's should belong to one shop")
        else:
            checked_order = OrderCreated(
                account_id=item.account_id,
                total=item.total,
                notes=item.notes,
                customer_order_id=item.customer_order_id,
                status=item.status,
                id=item.id,
                created_at=item.created_at,
                completed_at=item.completed_at,
                account_name=item.account.name,
            )
            items_with_schema.append(checked_order)

    return items_with_schema


@router.post(
    "/quote",
    response_model=OrderQuote,
    summary="Quote an order",
    description="Calculate gross line prices, shipping, and total from product IDs, quantities, and plans.",
)
def quote(data: OrderQuoteRequest = Body(...)) -> OrderQuote:
    shop = get_or_404(shop_crud.get(data.shop_id), f"Shop with id {data.shop_id} not found")
    return quote_order(shop, data, validate_stock=True)


@router.post(
    "/",
    response_model=OrderCreated,
    status_code=HTTPStatus.CREATED,
    summary="Create order",
    description=(
        "Submit a new customer order. The caller's IP is validated against the shop's allowlist. "
        "Unit prices, shipping, and totals are derived server-side from the product catalogue. "
        "If stock tracking is enabled the product availability is verified before the order is created. "
        "A Stripe customer is auto-created for new account names when the shop has Stripe configured."
    ),
)
def create(request: Request, data: OrderCreate = Body(...)) -> OrderCreated:
    logger.info("Saving order", data=data)

    shop_id = data.shop_id
    shop = get_or_404(shop_crud.get(shop_id), f"Shop with id {shop_id} not found")

    if data.account_name and not data.account_id:
        account = Account.query.filter(Account.shop_id == shop_id, Account.name == data.account_name).first()
        if account is not None:
            data.account_id = account.id
            del data.account_name
        else:
            details = {}
            try:
                stripe_client.configure_for_shop(shop)
            except StripeNotConfigured:
                # Shop has no Stripe key configured — proceed without
                # creating a Stripe customer (matches prior behavior).
                logger.info(
                    "Skipping Stripe customer creation: shop has no stripe_secret_key",
                    shop_id=str(shop.id),
                    account_name=data.account_name,
                )
            else:
                # Stripe is remote and slow, and nothing needs the database until the account insert below:
                # give the pooled connection back for the duration of the call.
                db.release_connection()
                customer = stripe.Customer.create(email=data.account_name)
                details["stripe_customer_id"] = customer.id

            account_data = AccountCreate(shop_id=data.shop_id, name=data.account_name, details=details)
            account = account_crud.create(obj_in=account_data)
            data.account_id = account.id
            del data.account_name

    if not is_ip_allowed(request, shop) and str(data.account_id) != "0999fbcd-a72b-4cc2-abbe-41ccd466cdaf":
        # allow test table to bypass IP check if any
        raise_status(HTTPStatus.BAD_REQUEST, "NOT_ON_SHOP_WIFI")

    order_quote = quote_order(shop, data, validate_stock=True)

    status = "pending"
    completed_at = None
    if str(data.account_id) == "0999fbcd-a72b-4cc2-abbe-41ccd466cdaf":
        # Test table -> flag it complete
        status = "complete"
        completed_at = datetime.now()

    # Compute shipping fee from shop config and recompute the persisted total
    # server-side from the authoritative line prices so it can't be manipulated
    # by the client.
    order = order_crud.create_with_next_customer_order_id(
        obj_in=OrderPersisted(
            account_id=data.account_id,
            total=order_quote.total,
            notes=data.notes,
            customer_order_id=None,
            status=status,
            shipping_fee_inc_btw=order_quote.shipping_fee_inc_btw,
            shop_id=shop_id,
            order_info=order_quote.order_info,
            completed_at=completed_at,
        )
    )

    created_order = OrderCreated(
        account_id=order.account_id,
        total=order.total,
        customer_order_id=order.customer_order_id,
        notes=order.notes,
        status=order.status,
        id=order.id,
        order_info=order.order_info,
        created_at=order.created_at,
        completed_at=order.completed_at,
        account_name=order.account.name,
        shipping_fee_inc_btw=order.shipping_fee_inc_btw,
    )
    logger.info(
        "Order created successfully",
        order_id=str(order.id),
        customer_order_id=order.customer_order_id,
        shop_id=str(shop_id),
        total=float(order.total) if order.total else 0.0,
        status=order.status,
    )
    return created_order


@router.patch(
    "/{order_id}",
    response_model=OrderUpdated,
    status_code=HTTPStatus.CREATED,
    summary="Update order status",
    description=(
        "Partially update an order — typically to mark it `complete` or `cancelled`. "
        "Setting status to `complete` triggers stock deduction (if enabled), a Discord webhook "
        "notification, and an order confirmation email. Idempotent: setting the same status twice is a no-op. "
        "Without credentials, `complete` is only accepted for an order paid through its linked Stripe "
        "PaymentIntent, which is verified first; orders paid through `POST /shops/{shop_id}/payments/` are "
        "completed by the backend. Shop staff (a credential for the order's shop) may complete any order by hand."
    ),
)
def patch(
    *,
    order_id: UUID,
    item_in: OrderStatusUpdate,
    principal: Principal | None = Depends(optional_principal),
) -> OrderUpdated:
    payment = _fetch_completion_payment(order_id) if item_in.status == "complete" else None
    # Row lock: a second update for the same order (double submit, retry, Stripe
    # redirect) blocks here until the first one commits, then re-reads the committed
    # status and takes the early exit below instead of repeating the side effects.
    order = get_or_404(order_crud.get(order_id, for_update=True), "Order not found")

    # Early exit if status of request is the same as in db, as or right now there is you cant cancel or complete an order again
    if item_in.status and order.status == item_in.status:
        logger.info(
            "Order status is already set",
            order_id=str(order_id),
            shop_id=str(order.shop_id),
            status=item_in.status,
        )
        return order_updated(order)

    shop_id = order.shop_id
    shop = get_or_404(shop_crud.get(shop_id), f"Shop with ID {shop_id} not found")

    # Without a Stripe intent there is no payment this route can verify: only the shop's own staff may complete
    # such an order by hand (the shop editor's "mark as complete"). Payments-API orders complete from their
    # verified webhook or poll instead.
    if item_in.status == "complete" and not order.stripe_payment_intent_id:
        if principal is None:
            logger.warning("Refused anonymous completion of an order without a payment", order_id=str(order_id))
            raise_status(HTTPStatus.UNAUTHORIZED, "ORDER_PAYMENT_REQUIRED: completing this order needs shop staff")
        if not principal.may_touch(shop_id):
            raise_status(HTTPStatus.FORBIDDEN, "ORDER_PAYMENT_REQUIRED: completing this order needs shop staff")
        logger.info("Order completed by hand", order_id=str(order_id), shop_id=str(shop_id), by=principal.label)

    if item_in.status == "complete" and order.stripe_payment_intent_id:
        if payment is None:
            logger.warning(
                "Order payment verification rejected",
                order_id=str(order_id),
                shop_id=str(shop_id),
                payment_intent_id=order.stripe_payment_intent_id,
                error="The order's payment changed during verification",
            )
            raise_status(HTTPStatus.CONFLICT, "The order's payment changed; retry completion")
        products = product_crud.get_many_by_shop_id(order.shop_id, (line["product_id"] for line in order.order_info))
        try:
            shipping_address = verified_shipping_address(
                payment,
                payment_intent_id=order.stripe_payment_intent_id,
                customer_id=order.stripe_payment_customer_id or stripe_client.get_customer_id(order.account),
                total=order.total,
                requires_shipping=any(product.shippable for product in products.values()),
            )
        except (OrderPaymentMismatch, stripe_client.StripeCustomerMissing) as exc:
            logger.warning(
                "Order payment verification rejected",
                order_id=str(order_id),
                shop_id=str(shop_id),
                payment_intent_id=order.stripe_payment_intent_id,
                error=str(exc),
            )
            raise_status(HTTPStatus.CONFLICT, str(exc))
        if order.shipping_address is None:
            order.shipping_address = shipping_address

    if item_in.status in {"complete", "cancelled"} and not order.completed_at:
        mark_completed(order)

    # The status change and the stock deduction are one transaction: nothing is
    # committed until every product is found and deducted, so a failure halfway
    # leaves the order pending with its stock untouched.
    order = order_crud.update(db_obj=order, obj_in=item_in, commit=False)

    if item_in.status == "complete" and stock_tracking_enabled(shop):
        deduct_stock(order)

    payment_intent_id = order.stripe_payment_intent_id
    has_shipping_address = bool(order.shipping_address)
    db.session.commit()
    logger.info(
        "Order status updated",
        order_id=str(order_id),
        shop_id=str(shop_id),
        new_status=item_in.status,
        payment_intent_id=payment_intent_id,
        has_shipping_address=has_shipping_address,
    )

    updated_order = order_updated(order)
    if item_in.status == "complete":
        notify_order_complete(order, shop)
    return updated_order


def _fetch_completion_payment(order_id: UUID) -> dict | None:
    """Read Stripe before taking the completion lock, without holding a DB connection.

    Completion re-reads and verifies the linked ID under its lock; a concurrent
    completion takes the existing idempotent exit without changing the snapshot.
    Legacy/non-Stripe orders retain their previous completion behavior.
    """
    order = get_or_404(order_crud.get(order_id), "Order not found")
    if order.status == "complete" or not order.stripe_payment_intent_id:
        db.release_connection()
        return None
    payment_intent_id = order.stripe_payment_intent_id
    shop = get_or_404(shop_crud.get(order.shop_id), "Shop not found")
    shop_id = str(shop.id)
    if not shop.stripe_secret_key:
        logger.error(
            "Stripe is not configured for order payment verification",
            order_id=str(order_id),
            shop_id=shop_id,
            payment_intent_id=payment_intent_id,
        )
        raise_status(HTTPStatus.BAD_GATEWAY, "Stripe is not configured for this order's shop")
    api_key = shop.stripe_secret_key
    db.release_connection()
    try:
        return fetch_payment_intent(payment_intent_id, api_key=api_key)
    except stripe.error.StripeError:
        logger.exception(
            "Failed to verify order payment",
            order_id=str(order_id),
            shop_id=shop_id,
            payment_intent_id=payment_intent_id,
        )
        raise_status(HTTPStatus.BAD_GATEWAY, "Unable to verify order payment; retry completion")


@router.get(
    "/stock/{order_id}",
    response_model=bool,
    summary="Check order stock availability",
    description="Returns `true` if all products in the order have sufficient stock, `false` otherwise. Only meaningful when the shop has stock tracking enabled.",
)
def get_order_products_in_stock(order_id: UUID) -> bool:
    order = get_or_404(order_crud.get(order_id), "Order not found")

    shop_id = order.shop_id
    shop = get_or_404(shop_crud.get(shop_id), f"Shop with ID {shop_id} not found")

    if shop.config["toggles"]["enable_stock_on_products"]:
        products = product_crud.get_many_by_shop_id(shop_id, (line["product_id"] for line in order.order_info))
        for order_product in order.order_info:
            product = products.get(as_uuid(order_product["product_id"]))
            if not product or product.stock < order_product["quantity"]:
                return False

    return True
