"""Order completion side effects, shared by the orders PATCH endpoint and the payments flow.

Completing an order deducts stock and sends the confirmation mail and Discord
ping. The legacy PATCH (still used by subscriptions and older frontends) and a
verified provider payment (webhook or poll) must do exactly the same thing, and
must do it once: :func:`complete_order` locks the order row and is a no-op for
an order that is already complete, so PSP webhook retries, a poll racing a
webhook, and a racing legacy PATCH are all harmless.
"""

from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import structlog

from server.api.route_helpers import get_or_404
from server.crud.crud_account import account_crud
from server.crud.crud_order import order_crud
from server.crud.crud_product import as_uuid, product_crud
from server.crud.crud_shop import shop_crud
from server.db import db
from server.db.models import OrderTable, ShopTable
from server.mail import send_order_confirmation_emails
from server.schemas import ProductUpdate
from server.settings import mail_settings
from server.utils.discord.discord import post_discord_order_complete

logger = structlog.get_logger(__name__)


def stock_tracking_enabled(shop: ShopTable) -> bool:
    # Older shop rows may carry an empty or non-dict config.
    config = shop.config if isinstance(shop.config, dict) else {}
    return bool((config.get("toggles") or {}).get("enable_stock_on_products"))


def deduct_stock(order: OrderTable) -> None:
    """Deduct the order's quantities from product stock inside the caller's transaction.

    Product rows are locked in a fixed order so two orders sharing products can't
    deadlock, and each deduction starts from the locked (current) stock so
    concurrent completions can't overwrite each other's deduction.
    """
    lines = sorted(order.order_info, key=lambda item: str(item["product_id"]))
    # One locked query for every line; ``ORDER BY id ... FOR UPDATE`` takes the row locks in id order.
    products = product_crud.get_many_by_shop_id(order.shop_id, (line["product_id"] for line in lines), for_update=True)
    for order_product in lines:
        product = get_or_404(
            products.get(as_uuid(order_product["product_id"])),
            f"Product {order_product['product_id']} not found for this shop",
        )
        new_stock = product.stock - order_product["quantity"]
        logger.info(
            "Updating stock for product", product_id=str(product.id), old_stock=product.stock, new_stock=new_stock
        )
        # PATCH semantics: only the field we actually change (see ProductUpdate).
        product_crud.update(db_obj=product, obj_in=ProductUpdate(stock=new_stock), commit=False)


def notify_order_complete(order: OrderTable, shop: ShopTable) -> None:
    """Best-effort confirmation mail and Discord ping for a committed completion.

    Runs after the commit, so it can never fire for a write that rolled back. It talks to SMTP and Discord:
    gather what it needs from the ORM first and give the pooled connection back before the first remote call.
    Failures are logged, never raised: a flaky SMTP server must not undo a successful payment.
    """
    account = account_crud.get(order.account_id) if order.account_id else None
    account_name = account.name if account else None
    discord_webhook = shop.discord_webhook
    shop_name = shop.name
    # Plain values for Discord: reading the expired ORM order there would reopen a connection mid-call.
    discord_order = SimpleNamespace(customer_order_id=order.customer_order_id, total=order.total)

    # Builds the mails from the database, releases the connection, then sends.
    if mail_settings.SHOP_MAIL_ENABLED and account:
        try:
            send_order_confirmation_emails(order=order, shop=shop, account=account)
        except Exception as e:
            logger.error("Failed to send order confirmation email", error=str(e))
    else:
        db.release_connection()

    try:
        if discord_webhook is not None and account_name:
            post_discord_order_complete(
                f"New order from {account_name}",
                botname=shop_name,
                webhook=discord_webhook,
                order=discord_order,
                email=account_name,
            )
    except Exception as e:
        logger.error("Failed to post to Discord: ", error=str(e))


def complete_order(
    order_id: UUID, *, verify: Callable[[OrderTable], dict[str, Any] | None] | None = None
) -> OrderTable:
    """Idempotently mark a paid order ``complete`` and run its side effects once.

    ``verify`` runs with the order row locked and still pending: it checks the payment against the order and
    returns the delivery snapshot to store (only when the order has none yet), or raises to refuse completion,
    in which case nothing is written. Returns the order; an order that is not pending (already complete, or
    cancelled) is returned unchanged.
    """
    # Row lock: a concurrent completion blocks here until the first commits, then sees status 'complete'.
    order = get_or_404(order_crud.get(order_id, for_update=True), "Order not found")
    if order.status != "pending":
        if order.status != "complete":
            logger.error(
                "Paid payment for an order that is not pending; refund or reopen manually",
                order_id=str(order_id),
                shop_id=str(order.shop_id),
                status=order.status,
            )
        db.session.commit()
        return order

    try:
        shipping_address = verify(order) if verify else None
    except Exception:
        # Nothing was written: end the transaction to release the row lock.
        db.session.commit()
        raise
    shop = get_or_404(shop_crud.get(order.shop_id), f"Shop with ID {order.shop_id} not found")
    if order.shipping_address is None and shipping_address is not None:
        order.shipping_address = shipping_address
    order.status = "complete"
    if not order.completed_at:
        order.completed_at = datetime.now()
    # Status and stock are one transaction: a missing product leaves the order pending with stock untouched.
    if stock_tracking_enabled(shop):
        deduct_stock(order)
    db.session.commit()
    logger.info(
        "Order completed by payment",
        order_id=str(order_id),
        shop_id=str(order.shop_id),
        has_shipping_address=bool(order.shipping_address),
    )
    notify_order_complete(order, shop)
    return order
