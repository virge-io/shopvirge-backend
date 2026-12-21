# Copyright 2024 René Dohmen <acidjunk@gmail.com>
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
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

import sqlalchemy
import structlog
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    TypeDecorator,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import DontWrapMixin
from sqlalchemy.orm import backref, relationship, with_loader_criteria
from sqlalchemy_utils import UUIDType

from server.db.database import BaseModel, WrappedSession

logger = structlog.get_logger(__name__)

TAG_LENGTH = 100
STATUS_LENGTH = 255


class UtcTimestampException(Exception, DontWrapMixin):
    pass


class UtcTimestamp(TypeDecorator):
    """Timestamps in UTC.

    This column type always returns timestamps with the UTC timezone, regardless of the database/connection time zone
    configuration. It also guards against accidentally trying to store Python naive timestamps (those without a time
    zone).
    """

    impl = sqlalchemy.types.TIMESTAMP(timezone=True)
    cache_ok = False
    python_type = datetime

    def process_bind_param(self, value: Optional[datetime], dialect: Dialect) -> datetime | None:
        if value is not None:
            if value.tzinfo is None:
                raise UtcTimestampException(f"Expected timestamp with tzinfo. Got naive timestamp {value!r} instead")
        return value

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.astimezone(timezone.utc) if value else value


class SoftDeleteMixin:
    """Soft delete support: rows with a non-NULL ``deleted_at`` are trashed, not gone.

    NOTE: every SELECT that runs through the ORM session automatically excludes
    soft-deleted rows via the ``do_orm_execute`` listener at the bottom of this
    module. Code that must see trashed rows (trash listing, restore, purge) opts
    out per statement with ``.execution_options(include_deleted=True)``.
    ``Session.get()`` (identity-map lookups) can bypass the listener, so
    ``CRUDBase.get``/``get_id`` re-check ``deleted_at`` explicitly.
    """

    deleted_at = Column(UtcTimestamp, nullable=True, index=True)


class ShopTable(BaseModel):
    __tablename__ = "shops"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    name = Column(String(255), nullable=False, unique=True, index=True)
    shop_type = Column(postgresql.JSONB(), nullable=False, server_default="{}")
    description = Column(String(255), unique=True)
    allowed_ips = Column(postgresql.JSONB())
    config = Column(postgresql.JSONB(), nullable=False, server_default="{}")
    config_version = Column(Integer, nullable=False, server_default="1")
    stripe_secret_key = Column(String(255), nullable=True)
    stripe_public_key = Column(String(255), nullable=True)
    # Which payment provider handles one-off checkout payments ("stripe", "mollie").
    # Provider-specific settings live in payment_config, keyed by provider id,
    # e.g. {"mollie": {"api_key": "live_..."}}. The stripe_* columns above stay
    # the source of truth for the stripe provider's keys.
    payment_provider = Column(String(32), nullable=False, server_default="stripe")
    payment_config = Column(postgresql.JSONB(), nullable=False, server_default="{}")
    vat_standard = Column(Numeric(5, 2), default=Decimal("21.00"))
    vat_lower_1 = Column(Numeric(5, 2), default=Decimal("10.00"))
    vat_lower_2 = Column(Numeric(5, 2), default=Decimal("5.00"))
    vat_lower_3 = Column(Numeric(5, 2), default=Decimal("2.00"))
    vat_special = Column(Numeric(5, 2), default=Decimal("12.00"))
    vat_zero = Column(Numeric(5, 2), default=Decimal("0.00"))
    internal_url = Column(String(255), nullable=True, server_default="")
    external_url = Column(String(255), nullable=True, server_default="")
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    discord_webhook = Column(String(255), nullable=True)
    modified_at = Column(
        UtcTimestamp,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
    )
    shop_to_category = relationship(
        "CategoryTable", back_populates="shop", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self):
        return self.name


class TagTable(SoftDeleteMixin, BaseModel):
    __tablename__ = "tags"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    name = Column(String(60), index=True)

    shop = relationship("ShopTable", lazy=True)
    products_to_tags = relationship("ProductToTagTable", cascade="all, delete-orphan", passive_deletes=True)
    translation = relationship(
        "TagTranslationTable",
        back_populates="tag",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )

    def __repr__(self):
        return f"{self.shop.name}: {self.translation.main_name}"


class TagTranslationTable(BaseModel):
    __tablename__ = "tag_translations"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    tag_id = Column("tag_id", UUIDType, ForeignKey("tags.id", ondelete="CASCADE"), index=True)
    main_name = Column(String(TAG_LENGTH), index=True, nullable=False)
    alt1_name = Column(String(TAG_LENGTH), index=True, nullable=True)
    alt2_name = Column(String(TAG_LENGTH), index=True, nullable=True)
    tag = relationship("TagTable", back_populates="translation")


class Account(BaseModel):
    __tablename__ = "accounts"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    name = Column(String(255))
    # a hash for the name, so sensible info can be used as an identifier
    hash_name = Column(String(255), nullable=True, index=True)
    # details for address and customer name
    details = Column("details", JSON, nullable=True)
    shop = relationship("ShopTable", lazy=True)

    # Order creation looks an account up by (shop, name); without this the lookup scans the shop's accounts.
    __table_args__ = (sqlalchemy.Index("ix_accounts_shop_id_name", "shop_id", "name"),)

    def __repr__(self):
        return f"{self.shop.name}: {self.name}"


class CategoryTable(SoftDeleteMixin, BaseModel):
    __tablename__ = "categories"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    color = Column(String(20), default="#376E1A")
    # Todo: deal with translation in a correct way
    icon = Column(String(TAG_LENGTH), nullable=True)
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    shop = relationship("ShopTable", back_populates="shop_to_category", lazy=True)
    order_number = Column(Integer, default=0)
    main_image = Column(String(255), index=True)
    alt1_image = Column(String(255), index=True)
    alt2_image = Column(String(255), index=True)
    translation = relationship(
        "CategoryTranslationTable",
        back_populates="category",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )

    def __repr__(self):
        return f"{self.shop.name}: {self.translation.main_name}"


class CategoryTranslationTable(BaseModel):
    __tablename__ = "category_translations"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    category_id = Column("category_id", UUIDType, ForeignKey("categories.id", ondelete="CASCADE"), index=True)
    main_name = Column(String(255), index=True, nullable=False)
    main_description = Column(String(), index=True, nullable=False)
    alt1_name = Column(String(255), index=True, nullable=True)
    alt1_description = Column(String(), index=True, nullable=True)
    alt2_name = Column(String(255), index=True, nullable=True)
    alt2_description = Column(String(), index=True, nullable=True)
    category = relationship("CategoryTable", back_populates="translation")


class OrderTable(BaseModel):
    __tablename__ = "orders"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    customer_order_id = Column(Integer)
    notes = Column(String, nullable=True)
    shop_id = Column(UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    account_id = Column(UUIDType, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True, index=True)
    order_info = Column(postgresql.JSONB())
    total = Column(Numeric(12, 2))
    shipping_fee_inc_btw = Column(Numeric(12, 2), nullable=True)
    # Internal checkout linkage and immutable delivery snapshot; never exposed by the public order schemas.
    stripe_payment_intent_id = Column(String(255), nullable=True)
    stripe_payment_customer_id = Column(String(255), nullable=True)
    shipping_address = Column(postgresql.JSONB(), nullable=True)
    status = Column(String(), default="pending")
    created_at = Column(DateTime, server_default=func.now())
    completed_at = Column(DateTime, nullable=True)

    shop = relationship("ShopTable", lazy=True)
    account = relationship("Account", backref=backref("accounts", uselist=False))

    def __repr__(self):
        return "<Order for shop: %s with total: %s>" % (self.shop.name, self.total)


class PaymentTable(BaseModel):
    """One payment attempt for an order at an external payment provider.

    Orders and payments are deliberately separate: a failed iDEAL payment
    followed by a successful retry gives two rows for one order. ``status``
    follows ``server.payments.base.PaymentStatus``; ``raw`` keeps a trimmed
    provider payload for debugging.
    """

    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("shop_id", "provider_payment_id", name="uq_payments_shop_provider_payment"),)
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    shop_id = Column(UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUIDType, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(32), nullable=False)
    provider_payment_id = Column(String(255), nullable=True)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(3), nullable=False, server_default="EUR")
    status = Column(String(16), nullable=False, server_default="created")
    raw = Column(postgresql.JSONB(), nullable=True)
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    modified_at = Column(
        UtcTimestamp,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
    )

    order = relationship("OrderTable", backref=backref("payments", uselist=True, passive_deletes=True))

    def __repr__(self):
        return f"<Payment {self.provider}:{self.provider_payment_id} {self.status} for order {self.order_id}>"


class ProductTable(SoftDeleteMixin, BaseModel):
    __tablename__ = "products"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    category_id = Column("category_id", UUIDType, ForeignKey("categories.id", ondelete="CASCADE"), index=True)
    price = Column(Numeric(12, 2), nullable=True)
    tax_category = Column(String(20), default="vat_standard")
    discounted_price = Column(Numeric(12, 2), nullable=True)
    discounted_from = Column(DateTime, nullable=True)
    discounted_to = Column(DateTime, nullable=True)
    recurring_price_monthly = Column(Numeric(12, 2), nullable=True)
    recurring_price_yearly = Column(Numeric(12, 2), nullable=True)
    max_one = Column(Boolean(), default=False)
    digital = Column(String(255), nullable=True)  # if provided: links to original asset
    shippable = Column(Boolean(), default=True)
    featured = Column(Boolean(), default=False)
    new_product = Column(Boolean(), default=False)
    order_number = Column(Integer, default=0)
    stock = Column(Integer, default=1)
    sku = Column(String(64), nullable=True)
    short_id = Column(String(12), nullable=True, index=True)
    image_1 = Column(String(255), index=True)
    image_2 = Column(String(255), index=True)
    image_3 = Column(String(255), index=True)
    image_4 = Column(String(255), index=True)
    image_5 = Column(String(255), index=True)
    image_6 = Column(String(255), index=True)
    # Groups products trashed together by one category cascade-delete, so the
    # whole batch can be restored in a single operation.
    deleted_batch_id = Column(UUIDType, nullable=True, index=True)
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    modified_at = Column(
        UtcTimestamp,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
    )

    # Every product response carries its translation: load them per batch (one ``IN`` query) instead of per row.
    translation = relationship(
        "ProductTranslationTable",
        back_populates="product",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
    shop = relationship("ShopTable", lazy=True)
    category = relationship("CategoryTable", lazy=True)
    tags = relationship(
        "TagTable",
        secondary="products_to_tags",
        backref=backref("products", lazy="dynamic", overlaps="products_to_tags"),
        overlaps="products_to_tags",
    )

    # All concrete attribute values for this product. Lazy on purpose: most product loads (quotes, stock
    # deduction, plain listings) never read them. Paths that render attributes opt in with
    # ``server.crud.crud_product.ATTRIBUTE_GRAPH`` so the whole graph comes in a handful of batched queries.
    attribute_values = relationship(
        "ProductAttributeValueTable",
        back_populates="product",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self):
        return f"{self.shop.name}: {self.translation.main_name}"


class ProductTranslationTable(BaseModel):
    __tablename__ = "product_translations"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    product_id = Column("product_id", UUIDType, ForeignKey("products.id", ondelete="CASCADE"), index=True)
    main_name = Column(String(255), index=True, nullable=False)
    main_description = Column(String(), index=True, nullable=False)
    main_description_short = Column(String(), index=True, nullable=False)
    alt1_name = Column(String(255), index=True, nullable=True)
    alt1_description = Column(String(), index=True, nullable=True)
    alt1_description_short = Column(String(), index=True, nullable=True)
    alt2_name = Column(String(255), index=True, nullable=True)
    alt2_description = Column(String(), index=True, nullable=True)
    alt2_description_short = Column(String(), index=True, nullable=True)

    product = relationship("ProductTable", back_populates="translation")


class ProductToTagTable(BaseModel):
    __tablename__ = "products_to_tags"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    product_id = Column("product_id", UUIDType, ForeignKey("products.id", ondelete="CASCADE"), index=True)
    tag_id = Column("tag_id", UUIDType, ForeignKey("tags.id", ondelete="CASCADE"), index=True)
    product = relationship("ProductTable", lazy=True, viewonly=True, overlaps="products,tags")
    tag = relationship("TagTable", lazy=True, viewonly=True, overlaps="products,products_to_tags,tags")


class License(BaseModel):
    __tablename__ = "licenses"
    # Todo: determine if we can get rid of the improviser_user and if we need a shop_id
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    name = Column(String(255), nullable=False)
    is_recurring = Column(Boolean, nullable=False)
    start_date = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    end_date = Column(UtcTimestamp)
    improviser_user = Column(UUIDType, nullable=False)
    seats = Column(Integer, nullable=False)
    order_id = Column(UUIDType, ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    modified_at = Column(
        UtcTimestamp,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
    )
    order = relationship("OrderTable", lazy=True)


class EarlyAccessTable(BaseModel):
    __tablename__ = "early_access"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    email = Column(String(255), unique=True)
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))


class InfoRequestTable(BaseModel):
    __tablename__ = "info_requests"
    id = Column(
        UUIDType,
        server_default=text("uuid_generate_v4()"),
        primary_key=True,
        index=True,
    )
    email = Column(String(255))
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    product_id = Column("product_id", UUIDType, ForeignKey("products.id", ondelete="CASCADE"), index=True)

    shop = relationship("ShopTable", lazy=True)
    product = relationship("ProductTable", lazy=True)


class FaqTable(BaseModel):
    __tablename__ = "faq"

    id = Column(
        UUIDType,
        primary_key=True,
        server_default=text("uuid_generate_v4()"),
        index=True,
    )
    question = Column(String(255), nullable=False)
    answer = Column(String(255), nullable=False)
    category = Column(String(100), nullable=False)  # or use Enum if needed later
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))
    modified_at = Column(
        UtcTimestamp,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
    )


class AttributeTable(SoftDeleteMixin, BaseModel):
    __tablename__ = "attributes"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), index=True)

    # A machine-friendly key (unique within a shop), e.g. "shoe_size", "clothing_size", "length"
    name = Column(String(60), index=True)

    # I removed this for now since it adds complexity, everthing can be strings for now
    # Optional hint about the attribute’s nature. You can omit it now or keep low-cardinality values like
    #   - "enum"  → has discrete options (see AttributeOptionTable)
    #   - "range" → values stored as range (e.g., "33-50")
    #   - "text"  → free-form string
    # value_kind = Column(String(20), nullable=True)

    # Short display unit or sizing system for this attribute.
    # Examples:
    #   - Physical: "cm", "mm", "in", "kg", "g", "L", "ml"
    #   - Sizes:   "EU", "US", "UK" (indicates the system for shoe/clothing sizes)
    #   - Other:   "W" (watt), "V" (volt)
    # Leave empty for free-text or when no unit/system is needed.
    unit = Column(String(20), nullable=True)

    shop = relationship("ShopTable", lazy=True)
    translation = relationship(
        "AttributeTranslationTable",
        back_populates="attribute",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
        lazy="selectin",
    )

    # One-to-many: all discrete choices (like XS/S/M/L/XL) that belong to this attribute when it acts as an enum.
    # For non-enum attributes, this list can be empty. Deleting an attribute deletes its options.
    options = relationship(
        "AttributeOptionTable",
        back_populates="attribute",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # All concrete product values that reference this attribute
    attribute_values = relationship(
        "ProductAttributeValueTable",
        back_populates="attribute",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (sqlalchemy.UniqueConstraint("shop_id", "name", name="uq_attribute_shop_name"),)


class AttributeTranslationTable(BaseModel):
    __tablename__ = "attribute_translations"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    attribute_id = Column("attribute_id", UUIDType, ForeignKey("attributes.id", ondelete="CASCADE"), index=True)
    main_name = Column(String(TAG_LENGTH), index=True, nullable=False)
    alt1_name = Column(String(TAG_LENGTH), index=True, nullable=True)
    alt2_name = Column(String(TAG_LENGTH), index=True, nullable=True)

    attribute = relationship("AttributeTable", back_populates="translation")


class AttributeOptionTable(SoftDeleteMixin, BaseModel):
    __tablename__ = "attribute_options"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    attribute_id = Column("attribute_id", UUIDType, ForeignKey("attributes.id", ondelete="CASCADE"), index=True)
    # Compact, language-agnostic key for the option. Example values: "XS", "S", "M", "L", "XL"
    value_key = Column(String(60), index=True)

    attribute = relationship("AttributeTable", back_populates="options", lazy=True)
    # All product attribute values that use this option
    values = relationship(
        "ProductAttributeValueTable",
        back_populates="option",
        passive_deletes=True,
    )

    translation = relationship(
        "AttributeOptionTranslationTable",
        back_populates="option",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
        lazy="selectin",
    )

    __table_args__ = (sqlalchemy.UniqueConstraint("attribute_id", "value_key", name="uq_attribute_option_key"),)


class AttributeOptionTranslationTable(BaseModel):
    __tablename__ = "attribute_option_translations"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    option_id = Column("option_id", UUIDType, ForeignKey("attribute_options.id"))
    main_name = Column(String(TAG_LENGTH), index=True, nullable=False)
    alt1_name = Column(String(TAG_LENGTH), index=True, nullable=True)
    alt2_name = Column(String(TAG_LENGTH), index=True, nullable=True)

    option = relationship("AttributeOptionTable", back_populates="translation")


class ProductAttributeValueTable(BaseModel):
    __tablename__ = "product_attribute_values"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    product_id = Column("product_id", UUIDType, ForeignKey("products.id", ondelete="CASCADE"), index=True)
    attribute_id = Column("attribute_id", UUIDType, ForeignKey("attributes.id"), index=True)

    # For enumerations (points to AttributeOptionTable). Can be NULL for free-form values.
    option_id = Column("option_id", UUIDType, ForeignKey("attribute_options.id"), nullable=True, index=True)

    product = relationship("ProductTable", back_populates="attribute_values", lazy=True)
    attribute = relationship("AttributeTable", back_populates="attribute_values", lazy=True)
    option = relationship("AttributeOptionTable", back_populates="values", lazy=True)

    # Prevent exact duplicates while allowing multiple options per product+attribute,
    # and multiple distinct free-form values when needed.
    __table_args__ = (
        sqlalchemy.UniqueConstraint(
            "product_id",
            "attribute_id",
            "option_id",
            name="uq_pav_product_attribute_option_value",
        ),
    )


class RevisionTable(BaseModel):
    __tablename__ = "revisions"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    shop_id = Column(UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    # 'product' | 'category' | 'tag' | 'attribute'. entity_id has no FK on purpose:
    # revisions must survive hard purges of the entity and future model churn.
    entity_type = Column(String(30), nullable=False)
    entity_id = Column(UUIDType, nullable=False)
    # Monotonic per (entity_type, entity_id), starting at 1
    revision_no = Column(Integer, nullable=False)
    # create | update | delete | restore | baseline
    action = Column(String(20), nullable=False)
    # Version of the snapshot structure in `data`. Bump only for structural reshapes
    # (renamed/nested keys); plain column additions/removals are handled at restore
    # time by intersecting snapshot keys with the current model columns.
    schema_version = Column(Integer, nullable=False, server_default="1")
    # Full aggregate snapshot; see server/services/revisions.py for the shape.
    data = Column(postgresql.JSONB(), nullable=False)
    # "cognito:<sub>" or "api_key:<uuid>"
    created_by = Column(String(128), nullable=True)
    # 'rest' | 'mcp'
    source = Column(String(10), nullable=False, server_default="rest")
    created_at = Column(UtcTimestamp, server_default=text("CURRENT_TIMESTAMP"))

    __table_args__ = (
        sqlalchemy.UniqueConstraint("entity_type", "entity_id", "revision_no", name="uq_revision_entity_no"),
        sqlalchemy.Index("ix_revisions_entity", "entity_type", "entity_id", "revision_no"),
    )


class ApiKeyTable(BaseModel):
    __tablename__ = "api_keys"

    id = Column(UUIDType, server_default=text("uuid_generate_v4()"), primary_key=True, index=True)
    shop_id = Column("shop_id", UUIDType, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    prefix = Column(String(16), nullable=False, index=True)
    # sha256 of the plaintext key — indexed for O(1) lookup. Plaintext is
    # opaque (32 random bytes), so the SHA pre-image space is effectively
    # infinite; the fingerprint is safe to leak in logs.
    fingerprint = Column(String(64), nullable=False, unique=True, index=True)
    # bcrypt hash of the plaintext key — verified after the fingerprint
    # lookup so a leaked DB doesn't immediately yield usable keys even if
    # SHA256 is ever weakened.
    encrypted_key = Column(String, nullable=False)
    created_by_sub = Column(String(64), nullable=True)
    created_at = Column(UtcTimestamp, nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    last_used_at = Column(UtcTimestamp, nullable=True)
    revoked_at = Column(UtcTimestamp, nullable=True)

    shop = relationship("ShopTable", lazy=True)


@event.listens_for(WrappedSession, "do_orm_execute")
def _exclude_soft_deleted(execute_state) -> None:
    """Exclude soft-deleted rows from every ORM SELECT by default.

    Applies ``deleted_at IS NULL`` to all entities inheriting SoftDeleteMixin in the
    statement, including their eager/lazy relationship loads (the criteria propagate
    from the top-level statement). Opt out per statement with
    ``.execution_options(include_deleted=True)``.
    """
    if (
        execute_state.is_select
        and not execute_state.is_column_load
        and not execute_state.is_relationship_load
        and not execute_state.execution_options.get("include_deleted", False)
    ):
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(SoftDeleteMixin, lambda cls: cls.deleted_at.is_(None), include_aliases=True)
        )
