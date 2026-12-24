# Copyright 2026 René Dohmen <acidjunk@gmail.com>
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Stripe payment provider (PaymentIntents, in-page confirmation flow).

Credentials come from the per-shop columns ``stripe_secret_key`` /
``stripe_public_key``. The optional webhook signing secret lives in
``shop.payment_config["stripe"]["webhook_secret"]``.

Creating a payment goes through :func:`server.services.stripe_checkout.start_onetime_payment`,
the same code the legacy ``POST /shops/{shop_id}/stripe/`` route runs: one
intent per order, linked to the order and the account's Stripe customer.
Completion verifies the intent against the order exactly like the legacy
completion PATCH and stores its shipping address.
"""

from collections.abc import Mapping
from typing import Any

import stripe
import structlog

from server.crud.crud_product import product_crud
from server.db.models import OrderTable
from server.payments.base import (
    PaymentEvent,
    PaymentProvider,
    PaymentProviderNotConfigured,
    PaymentRequest,
    PaymentSession,
    PaymentStatus,
    PaymentVerificationFailed,
    PaymentWebhookInvalid,
    ShopPaymentSettings,
)
from server.services import stripe_client
from server.services.order_payment import OrderPaymentMismatch, fetch_payment_intent, verified_shipping_address
from server.services.stripe_checkout import start_onetime_payment

logger = structlog.get_logger(__name__)

# https://docs.stripe.com/payments/paymentintents/lifecycle
STRIPE_INTENT_STATUS_MAP = {
    "requires_payment_method": PaymentStatus.PENDING,
    "requires_confirmation": PaymentStatus.PENDING,
    "requires_action": PaymentStatus.PENDING,
    "processing": PaymentStatus.PENDING,
    "requires_capture": PaymentStatus.PENDING,
    "succeeded": PaymentStatus.PAID,
    "canceled": PaymentStatus.CANCELED,
}

STRIPE_EVENT_STATUS_MAP = {
    "payment_intent.succeeded": PaymentStatus.PAID,
    "payment_intent.payment_failed": PaymentStatus.FAILED,
    "payment_intent.canceled": PaymentStatus.CANCELED,
}


def _as_dict(obj: Any) -> dict[str, Any]:
    return obj.to_dict_recursive() if hasattr(obj, "to_dict_recursive") else dict(obj)


def _trimmed(intent: dict[str, Any]) -> dict[str, Any]:
    """What we keep on the payment row: no client secret, no shipping address."""
    return {key: intent.get(key) for key in ("id", "status", "amount", "amount_received", "currency")}


# https://docs.stripe.com/api/payment_intents/cancel
STRIPE_CANCELABLE_STATUSES = {"requires_payment_method", "requires_confirmation", "requires_action", "requires_capture"}


class StripeProvider(PaymentProvider):
    id = "stripe"
    collects_shipping_address = True
    resumes_order_payment = True

    def _api_key(self, shop: ShopPaymentSettings) -> str:
        if not shop.stripe_secret_key:
            raise PaymentProviderNotConfigured(f"Shop {shop.shop_id} has no stripe_secret_key configured")
        return shop.stripe_secret_key

    def create_payment(self, *, shop: ShopPaymentSettings, request: PaymentRequest) -> PaymentSession:
        intent = _as_dict(start_onetime_payment(request.order_id, shop.shop_id, api_key=self._api_key(shop)))
        return PaymentSession(
            provider_payment_id=str(intent["id"]),
            status=STRIPE_INTENT_STATUS_MAP.get(intent.get("status"), PaymentStatus.PENDING),
            flow="client_confirmation",
            client_secret=str(intent["client_secret"]),
            publishable_key=shop.stripe_public_key,
            raw=_trimmed(intent),
        )

    def handle_webhook(
        self, *, shop: ShopPaymentSettings, body: bytes, headers: Mapping[str, str]
    ) -> PaymentEvent | None:
        webhook_secret = shop.provider_config(self.id).get("webhook_secret")
        if not webhook_secret:
            raise PaymentProviderNotConfigured(
                f"Shop {shop.shop_id} has no Stripe webhook secret in payment_config['stripe']['webhook_secret']"
            )

        signature = headers.get("stripe-signature", "")
        try:
            event = stripe.Webhook.construct_event(body, signature, webhook_secret)
        except (ValueError, stripe.error.SignatureVerificationError) as e:
            raise PaymentWebhookInvalid(str(e)) from e

        status = STRIPE_EVENT_STATUS_MAP.get(event["type"])
        if status is None:
            return None

        intent = _as_dict(event["data"]["object"])
        return PaymentEvent(
            provider_payment_id=str(intent["id"]),
            status=status,
            raw=_trimmed(intent) | {"event_type": event["type"]},
            payload=intent,
        )

    def get_status(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> PaymentEvent:
        intent = fetch_payment_intent(provider_payment_id, api_key=self._api_key(shop))
        return PaymentEvent(
            provider_payment_id=provider_payment_id,
            status=STRIPE_INTENT_STATUS_MAP.get(intent.get("status"), PaymentStatus.PENDING),
            raw=_trimmed(intent),
            payload=intent,
        )

    def cancel_payment(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> bool:
        api_key = self._api_key(shop)
        if fetch_payment_intent(provider_payment_id, api_key=api_key).get("status") not in STRIPE_CANCELABLE_STATUSES:
            return False
        stripe.PaymentIntent.cancel(provider_payment_id, api_key=api_key)
        return True

    def completion_shipping_address(self, *, order: OrderTable, event: PaymentEvent) -> dict[str, Any] | None:
        products = product_crud.get_many_by_shop_id(order.shop_id, (line["product_id"] for line in order.order_info))
        try:
            return verified_shipping_address(
                event.payload,
                payment_intent_id=order.stripe_payment_intent_id,
                customer_id=order.stripe_payment_customer_id or stripe_client.get_customer_id(order.account),
                total=order.total,
                requires_shipping=any(product.shippable for product in products.values()),
            )
        except (OrderPaymentMismatch, stripe_client.StripeCustomerMissing) as exc:
            raise PaymentVerificationFailed(str(exc)) from exc
