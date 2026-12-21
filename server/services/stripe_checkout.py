"""Stripe checkout steps shared by the legacy ``/stripe/`` routes and :class:`StripeProvider`.

Every function here gives the pooled DB connection back before talking to
Stripe and re-locks the order before writing the payment link, so a slow
Stripe never holds a connection and an overlapping completion cannot have its
payment replaced.
"""

from hashlib import sha256
from http import HTTPStatus
from typing import Any
from uuid import UUID

import stripe
import structlog
from fastapi import HTTPException

from server.api.error_handling import raise_status
from server.db import db
from server.db.models import Account, OrderTable, ShopTable
from server.schemas.base import quantize_money
from server.services import stripe_client

logger = structlog.get_logger(__name__)


def resume_checkout(order: OrderTable, shop: ShopTable, *, subscription: bool = False) -> dict[str, str] | None:
    """Reuse an already-linked payment, even after Stripe's idempotency-key retention expires."""
    if not order.stripe_payment_intent_id:
        return None
    order_id = str(order.id)
    shop_id = str(shop.id)
    payment_intent_id = order.stripe_payment_intent_id
    api_key = shop.stripe_secret_key
    db.release_connection()
    intent = stripe.PaymentIntent.retrieve(
        payment_intent_id, api_key=api_key, **({"expand": ["invoice.subscription"]} if subscription else {})
    )
    result = {"clientSecret": str(intent["client_secret"])}
    if subscription:
        linked_subscription = intent["invoice"]["subscription"]
        result["subscriptionId"] = (
            linked_subscription if isinstance(linked_subscription, str) else str(linked_subscription["id"])
        )
    logger.info(
        "Resumed checkout with linked payment intent",
        order_id=order_id,
        shop_id=shop_id,
        payment_intent_id=payment_intent_id,
        subscription_id=result.get("subscriptionId"),
    )
    return result


def save_payment_intent(order_id: UUID, payment_intent_id: str, customer_id: str) -> None:
    # The remote call ran without a DB connection. Re-lock before linking so an
    # overlapping completion cannot have its payment or delivery snapshot replaced.
    order = OrderTable.query.filter(OrderTable.id == order_id).with_for_update().populate_existing().one()
    if order.status != "pending":
        raise HTTPException(HTTPStatus.CONFLICT, "Only pending orders can create payments")
    if order.stripe_payment_intent_id and order.stripe_payment_intent_id != payment_intent_id:
        raise HTTPException(HTTPStatus.CONFLICT, "A payment is already linked; reload checkout")
    if order.stripe_payment_customer_id and order.stripe_payment_customer_id != customer_id:
        raise HTTPException(HTTPStatus.CONFLICT, "A different payment customer is already linked")
    order.stripe_payment_customer_id = customer_id
    order.stripe_payment_intent_id = payment_intent_id
    db.session.commit()


def get_stripe_customer(account_id: UUID, shop_id: UUID):
    account = Account.query.filter(Account.id == account_id, Account.shop_id == shop_id).first()
    return stripe_client.get_customer_id(account)


def replace_missing_customer(account_id: UUID, shop_id: UUID, failed_customer_id: str, *, api_key: str) -> str:
    """Resolve a missing customer without overwriting a concurrent replacement.

    Stripe idempotency coordinates remote creation across workers. A fresh locked
    read then selects the canonical local winner; no DB lock spans network I/O.
    """
    account = Account.query.filter(Account.id == account_id, Account.shop_id == shop_id).populate_existing().first()
    if not account:
        raise_status(HTTPStatus.NOT_FOUND, f"Account with id {account_id} not found")
    current_id = stripe_client.get_customer_id(account)
    if current_id != failed_customer_id:
        db.release_connection()
        return current_id
    email = account.name
    identity = f"{shop_id}:{account_id}:{failed_customer_id}".encode()
    idempotency_key = f"replace-customer-{sha256(identity).hexdigest()}"
    db.release_connection()
    customer = stripe.Customer.create(email=email, api_key=api_key, idempotency_key=idempotency_key)
    replacement_id = str(customer.id)
    account = (
        Account.query.filter(Account.id == account_id, Account.shop_id == shop_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not account:
        logger.error(
            "Account disappeared during Stripe customer replacement",
            account_id=str(account_id),
            shop_id=str(shop_id),
            replacement_customer_id=replacement_id,
        )
        raise_status(
            HTTPStatus.NOT_FOUND,
            "Account disappeared during Stripe customer replacement; the replacement customer could not be linked",
        )
    current_id = stripe_client.get_customer_id(account)
    if current_id == failed_customer_id:
        account.details = {**(account.details or {}), "stripe_customer_id": replacement_id}
        current_id = replacement_id
    db.session.commit()
    return current_id


def start_onetime_payment(order_id: UUID, shop_id: UUID, *, api_key: str | None) -> dict[str, Any]:
    """Return the order's one-off PaymentIntent, creating and linking it on first use.

    The caller has validated that the order is pending and payable. A repeat call
    reuses the linked intent, so the legacy route and the payments API share one
    intent per order (and one Stripe idempotency key: ``order-<id>-<customer>``).
    """
    order = OrderTable.query.filter(OrderTable.id == order_id, OrderTable.shop_id == shop_id).one()
    if order.stripe_payment_intent_id:
        payment_intent_id = order.stripe_payment_intent_id
        db.release_connection()
        intent = stripe.PaymentIntent.retrieve(payment_intent_id, api_key=api_key)
        logger.info(
            "Resumed checkout with linked payment intent",
            order_id=str(order_id),
            shop_id=str(shop_id),
            payment_intent_id=payment_intent_id,
            subscription_id=None,
        )
        return intent

    account_id = order.account_id
    total = order.total
    customer_id = get_stripe_customer(account_id, shop_id)
    intent_args = {
        "api_key": api_key,
        "amount": int(quantize_money(total) * 100),
        "currency": "eur",
        "payment_method_types": ["card", "ideal"],
        "setup_future_usage": "off_session",
        "customer": customer_id,
        "metadata": {"order_id": str(order_id), "shop_id": str(shop_id)},
        "idempotency_key": f"order-{order_id}-{customer_id}",
    }
    # Everything Stripe needs is in plain values now: give the pooled connection back for the remote call.
    db.release_connection()
    try:
        intent = stripe.PaymentIntent.create(**intent_args)
    except stripe.error.InvalidRequestError as exc:
        if not stripe_client.is_missing_customer_error(exc):
            raise
        customer_id = replace_missing_customer(account_id, shop_id, customer_id, api_key=api_key)
        logger.warning(
            "Replaced missing Stripe customer",
            order_id=str(order_id),
            shop_id=str(shop_id),
            customer_id=customer_id,
        )
        db.release_connection()
        intent = stripe.PaymentIntent.create(
            **(intent_args | {"customer": customer_id, "idempotency_key": f"order-{order_id}-{customer_id}"})
        )
    save_payment_intent(order_id, str(intent["id"]), customer_id)
    logger.info(
        "PaymentIntent created successfully",
        order_id=str(order_id),
        shop_id=str(shop_id),
        customer_id=customer_id,
        payment_intent_id=str(intent["id"]),
        amount=intent_args["amount"],
    )
    return intent
