from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from server.schemas.base import BoilerplateBaseModel, Money


class PostalAddress(BoilerplateBaseModel):
    line1: str = Field(min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    postal_code: str = Field(min_length=1, max_length=20)
    city: str = Field(min_length=1, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    # ISO 3166-1 alpha-2, e.g. "NL".
    country: str = Field(pattern=r"^[A-Za-z]{2}$")

    @field_validator("line1", "postal_code", "city")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()

    @field_validator("country")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


class ShippingAddress(BoilerplateBaseModel):
    """Delivery address, in the shape of the snapshot the Stripe flow stores on the order."""

    name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    address: PostalAddress

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()


class PaymentCreate(BoilerplateBaseModel):
    order_id: UUID
    # Where the PSP (or the frontend itself) sends the browser after the payment
    # attempt; ``{payment_id}`` in it is replaced with the new payment's id.
    return_url: str = Field(min_length=1, max_length=2000)
    # Required for shippable orders when the shop's provider does not collect the
    # address itself (Mollie); ignored by Stripe, which collects it in the Payment Element.
    shipping_address: ShippingAddress | None = None

    @field_validator("return_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("must be an absolute http(s) URL")
        return value


class PaymentSessionSchema(BoilerplateBaseModel):
    """Provider-agnostic 'what to do next' answer for a created payment."""

    payment_id: UUID
    order_id: UUID
    provider: str
    status: str
    amount: Money
    currency: str
    flow: Literal["redirect", "client_confirmation"]
    redirect_url: str | None = None
    client_secret: str | None = None
    publishable_key: str | None = None


class PaymentStatusSchema(BoilerplateBaseModel):
    payment_id: UUID
    order_id: UUID
    provider: str
    status: str
    order_status: str
