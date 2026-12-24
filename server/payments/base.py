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
"""Payment provider interface and the normalized objects providers speak in.

Providers never receive ORM objects: endpoints copy what a provider needs into
:class:`ShopPaymentSettings` / :class:`PaymentRequest` and give the pooled DB
connection back before the (slow) PSP call, the pattern the rest of the
checkout follows.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from server.db.models import OrderTable, ShopTable


class PaymentProviderError(Exception):
    """Base for everything a provider can raise; endpoints map it to HTTP errors."""


class PaymentProviderNotConfigured(PaymentProviderError):
    """The shop lacks the credentials/config needed by the selected provider."""


class PaymentWebhookInvalid(PaymentProviderError):
    """The webhook request failed verification (bad signature, garbled payload)."""


class PaymentVerificationFailed(PaymentProviderError):
    """A provider reported 'paid' but the payment does not match the order."""


class PaymentStatus(str, Enum):
    """Normalized payment lifecycle every provider's native statuses map onto."""

    CREATED = "created"
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    CANCELED = "canceled"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        return self in (PaymentStatus.PAID, PaymentStatus.FAILED, PaymentStatus.CANCELED, PaymentStatus.EXPIRED)


PaymentFlow = Literal["redirect", "client_confirmation"]


@dataclass(frozen=True)
class ShopPaymentSettings:
    """Plain copy of a shop's payment settings, safe to use without a DB connection."""

    shop_id: UUID
    shop_name: str
    stripe_secret_key: str | None
    stripe_public_key: str | None
    payment_config: dict[str, Any]

    @classmethod
    def from_shop(cls, shop: ShopTable) -> "ShopPaymentSettings":
        config = shop.payment_config if isinstance(shop.payment_config, dict) else {}
        return cls(
            shop_id=shop.id,
            shop_name=shop.name,
            stripe_secret_key=shop.stripe_secret_key,
            stripe_public_key=shop.stripe_public_key,
            payment_config=dict(config),
        )

    def provider_config(self, provider_id: str) -> dict[str, Any]:
        return self.payment_config.get(provider_id) or {}


@dataclass(frozen=True)
class PaymentRequest:
    """What a provider needs to start a payment for one order."""

    payment_id: UUID
    order_id: UUID
    account_id: UUID | None
    customer_order_id: int | None
    amount: Decimal
    currency: str
    return_url: str


@dataclass
class PaymentSession:
    """What the frontend needs to take a freshly created payment further.

    ``flow`` tells it how: ``redirect`` means send the browser to
    ``redirect_url`` (hosted checkout, Mollie); ``client_confirmation`` means
    confirm in-page with ``client_secret``/``publishable_key`` (Stripe
    Elements).
    """

    provider_payment_id: str
    status: PaymentStatus
    flow: PaymentFlow
    redirect_url: str | None = None
    client_secret: str | None = None
    publishable_key: str | None = None
    raw: dict[str, Any] | None = None


@dataclass
class PaymentEvent:
    """A verified, normalized status report about one provider payment.

    ``raw`` is persisted on the payment row; ``payload`` is the provider's full
    object, kept in memory only so completion can verify it (it may carry
    personal data such as the shipping address).
    """

    provider_payment_id: str
    status: PaymentStatus
    raw: dict[str, Any] | None = None
    payload: dict[str, Any] = field(default_factory=dict, repr=False)


class PaymentProvider(ABC):
    """One PSP integration. Stateless: per-shop credentials are passed per call."""

    id: str

    @abstractmethod
    def create_payment(self, *, shop: ShopPaymentSettings, request: PaymentRequest) -> PaymentSession:
        """Create (or resume) the payment at the PSP for ``request.amount``.

        Called without a DB connection held. Raises
        :class:`PaymentProviderNotConfigured` when the shop has no usable
        credentials. A provider may return an already-existing PSP payment for
        the order (Stripe reuses the order's linked PaymentIntent); the endpoint
        then answers with that attempt's row.
        """

    #: Whether the PSP collects the delivery address itself (Stripe's Address Element). When it does not, a
    #: shippable order needs ``shipping_address`` in ``POST /payments/``.
    collects_shipping_address: bool = False

    @abstractmethod
    def handle_webhook(
        self, *, shop: ShopPaymentSettings, body: bytes, headers: Mapping[str, str]
    ) -> PaymentEvent | None:
        """Verify an incoming webhook (raw body and headers) and normalize it.

        Returns ``None`` for events that are valid but irrelevant (e.g. a
        Stripe event type we don't act on). Raises
        :class:`PaymentWebhookInvalid` when verification fails.
        """

    @abstractmethod
    def get_status(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> PaymentEvent:
        """Fetch the current status from the PSP (poll-time sync / webhook fallback)."""

    #: Whether ``create_payment`` itself continues the order's open payment (Stripe keeps one intent per order).
    #: When it does not, the endpoint resumes or cancels an open attempt before starting a new one.
    resumes_order_payment: bool = False

    def resume_payment(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> PaymentSession | None:
        """A session to continue an open payment with, or ``None`` when the customer can't continue it."""
        return None

    def cancel_payment(self, *, shop: ShopPaymentSettings, provider_payment_id: str) -> bool:
        """Cancel an open payment at the PSP so it can no longer be paid. ``False`` when the PSP won't cancel it."""
        return False

    def completion_shipping_address(self, *, order: OrderTable, event: PaymentEvent) -> dict[str, Any] | None:
        """Check a 'paid' event against the order; return the delivery snapshot to store, if any.

        Runs inside the completion transaction with the order row locked. The
        default trusts the provider's verified status and contributes no
        address (Mollie: the address was captured when the payment was
        created). Raise :class:`PaymentVerificationFailed` to refuse completion.
        """
        return None
