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
"""Mollie payment provider (hosted checkout, redirect flow).

Shop config lives in ``shop.payment_config["mollie"]``:

    {"mollie": {"api_key": "live_..."}}

Mollie webhooks are unsigned by design: the webhook body only carries the
payment id, and verification consists of fetching that payment back from the
Mollie API with the shop's key and trusting only the API response.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

import structlog
from mollie.api.client import Client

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
from server.schemas.base import quantize_money
from server.settings import app_settings

logger = structlog.get_logger(__name__)

# https://docs.mollie.com/payments/status-changes
MOLLIE_STATUS_MAP = {
    "open": PaymentStatus.PENDING,
    "pending": PaymentStatus.PENDING,
    "authorized": PaymentStatus.PENDING,
    "paid": PaymentStatus.PAID,
    "failed": PaymentStatus.FAILED,
    "canceled": PaymentStatus.CANCELED,
    "expired": PaymentStatus.EXPIRED,
}


def _trimmed(mollie_payment: Any) -> dict[str, Any]:
    """The fields worth keeping on our payment row; the rest stays at Mollie."""
    data = dict(mollie_payment)
    return {key: data.get(key) for key in ("id", "mode", "status", "amount", "method", "createdAt", "paidAt")}


class MollieProvider(PaymentProvider):
    id = "mollie"

    def _get_client(self, shop: ShopPaymentSettings) -> Client:
        api_key = shop.provider_config(self.id).get("api_key")
        if not api_key:
            raise PaymentProviderNotConfigured(
                f"Shop {shop.shop_id} has no Mollie api_key in payment_config['mollie']['api_key']"
            )
        client = Client()
        client.set_api_key(api_key)
        return client

    def _webhook_url(self, shop: ShopPaymentSettings) -> str | None:
        base = app_settings.PUBLIC_BASE_URL.rstrip("/")
        if "localhost" in base or "127.0.0.1" in base:
            # Mollie refuses non-public webhook URLs. In local dev the
            # poll-time sync in GET /payments/{id} keeps statuses moving.
            return None
        return f"{base}/webhooks/payments/{self.id}/{shop.shop_id}"

    def create_payment(self, *, shop: ShopPaymentSettings, request: PaymentRequest) -> PaymentSession:
        client = self._get_client(shop)
        payload: dict[str, Any] = {
            "amount": {"currency": request.currency, "value": f"{quantize_money(request.amount):.2f}"},
            "description": f"Order #{request.customer_order_id} - {shop.shop_name}",
            "redirectUrl": request.return_url,
            "metadata": {"order_id": str(request.order_id), "payment_id": str(request.payment_id)},
        }
        webhook_url = self._webhook_url(shop)
        if webhook_url:
            payload["webhookUrl"] = webhook_url

        mollie_payment = client.payments.create(payload, idempotency_key=f"payment-{request.payment_id}")
        return PaymentSession(
            provider_payment_id=mollie_payment.id,
            status=MOLLIE_STATUS_MAP.get(mollie_payment.status, PaymentStatus.PENDING),
            flow="redirect",
            redirect_url=mollie_payment.checkout_url,
            raw=_trimmed(mollie_payment),
        )

    def handle_webhook(
        self, *, shop: ShopPaymentSettings, body: bytes, headers: Mapping[str, str]
    ) -> PaymentEvent | None:
        # Mollie posts ``id=tr_...`` form-encoded and nothing else.
        provider_payment_id = (parse_qs(body.decode("utf-8", "replace")).get("id") or [None])[0]
        if not provider_payment_id or not str(provider_payment_id).startswith("tr_"):
            raise PaymentWebhookInvalid("Mollie webhook without a payment id")
        # Fetch-back is the verification: never trust the webhook body itself.
        return self.get_status(shop=shop, provider_payment_id=str(provider_payment_id))

    def get_status(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> PaymentEvent:
        client = self._get_client(shop)
        mollie_payment = client.payments.get(provider_payment_id)
        return PaymentEvent(
            provider_payment_id=provider_payment_id,
            status=MOLLIE_STATUS_MAP.get(mollie_payment.status, PaymentStatus.PENDING),
            raw=_trimmed(mollie_payment),
            payload=dict(mollie_payment),
        )

    def resume_payment(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> PaymentSession | None:
        """An ``open`` payment still has its hosted checkout: send the customer back there."""
        mollie_payment = self._get_client(shop).payments.get(provider_payment_id)
        if mollie_payment.status != "open" or not mollie_payment.checkout_url:
            return None
        return PaymentSession(
            provider_payment_id=provider_payment_id,
            status=PaymentStatus.PENDING,
            flow="redirect",
            redirect_url=mollie_payment.checkout_url,
            raw=_trimmed(mollie_payment),
        )

    def cancel_payment(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> bool:
        client = self._get_client(shop)
        if not client.payments.get(provider_payment_id).is_cancelable:
            return False
        client.payments.delete(provider_payment_id, idempotency_key=f"cancel-{provider_payment_id}")
        return True

    def completion_shipping_address(self, *, order: OrderTable, event: PaymentEvent) -> dict[str, Any] | None:
        """Only the order the payment was made for, for its full amount, completes.

        The delivery address was stored on the order when the payment was created.
        """
        payload = event.payload
        amount = payload.get("amount") or {}
        metadata = payload.get("metadata") or {}
        if (
            metadata.get("order_id") != str(order.id)
            or amount.get("currency") != "EUR"
            or amount.get("value") != f"{quantize_money(order.total):.2f}"
        ):
            raise PaymentVerificationFailed("The Mollie payment does not match this order")
        return None
