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
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, List, Optional
from uuid import UUID

from pydantic import EmailStr, UrlConstraints
from pydantic_core import Url
from pydantic_extra_types.phone_numbers import PhoneNumber

from server.schemas.base import BoilerplateBaseModel, Money


class PhoneNumberNl(PhoneNumber):
    default_region_code = "NL"
    phone_format = "INTERNATIONAL"


HttpUrl = Annotated[
    Url,
    UrlConstraints(max_length=2083, allowed_schemes=["https"]),
]


class ShopEmptyBase(BoilerplateBaseModel):
    pass

    class Config:
        from_attributes = True


class ShopBase(BoilerplateBaseModel):
    name: str
    description: str
    internal_url: str | None = None
    external_url: str | None = None
    vat_standard: Money
    vat_lower_1: Money
    vat_lower_2: Money
    vat_lower_3: Money
    vat_special: Money
    vat_zero: Money


# Properties to receive via API on creation
class ShopCreate(ShopBase):
    pass


# Properties to receive via API on update
class ShopUpdate(ShopBase):
    modified_at: Optional[datetime]
    # Todo: deal with the commented params below
    # last_pending_order: Optional[str]
    # last_completed_order: Optional[str]
    allowed_ips: Optional[List[str]] = None


class ShopInDBBase(ShopBase):
    id: UUID

    class Config:
        from_attributes = True


# Additional properties to return via API
class ShopSchema(ShopInDBBase):
    pass


class ShopWithPrices(ShopInDBBase):
    # prices: List[dict]
    pass


class ShopCacheStatus(ShopEmptyBase):
    modified_at: Optional[datetime]


class ShopLanguageSlot(BoilerplateBaseModel):
    language_name: str | None = None
    enabled: bool = True


class ShopLanguages(BoilerplateBaseModel):
    """Which real language each translation slot (`main_*`, `alt1_*`, `alt2_*`) holds in one shop."""

    main: ShopLanguageSlot = ShopLanguageSlot()
    alt1: ShopLanguageSlot = ShopLanguageSlot(enabled=False)
    alt2: ShopLanguageSlot = ShopLanguageSlot(enabled=False)

    @classmethod
    def from_config(cls, config: dict | None) -> "ShopLanguages":
        """Read the mapping out of a shop's raw config JSON; a missing or partial config yields unset slots."""

        def as_dict(value: object) -> dict:
            return value if isinstance(value, dict) else {}

        config = as_dict(config)
        languages = as_dict(config.get("languages"))
        toggles = as_dict(config.get("toggles"))

        def slot(key: str, enabled: bool) -> ShopLanguageSlot:
            name = as_dict(languages.get(key)).get("language_name")
            return ShopLanguageSlot(language_name=name or None, enabled=enabled and bool(name))

        return cls(
            main=slot("main", True),
            alt1=slot("alt1", bool(toggles.get("language_alt1_enabled"))),
            alt2=slot("alt2", bool(toggles.get("language_alt2_enabled"))),
        )


class ShopAboutSlot(BoilerplateBaseModel):
    language_name: str | None = None
    about: str | None = None


class ShopAbout(BoilerplateBaseModel):
    """What a shop says about itself, per translation slot: the markdown of its storefront "About" page."""

    name: str
    main: ShopAboutSlot
    alt1: ShopAboutSlot
    alt2: ShopAboutSlot

    @classmethod
    def from_shop(cls, name: str, config: dict | None) -> "ShopAbout":
        """Read the about texts out of a shop's raw config JSON; a missing or partial config yields empty slots."""

        def as_dict(value: object) -> dict:
            return value if isinstance(value, dict) else {}

        languages = as_dict(as_dict(config).get("languages"))

        def slot(key: str) -> ShopAboutSlot:
            language = as_dict(languages.get(key))
            about = as_dict(language.get("static_texts")).get("about")
            return ShopAboutSlot(language_name=language.get("language_name") or None, about=about or None)

        return cls(name=name, main=slot("main"), alt1=slot("alt1"), alt2=slot("alt2"))


class MyShopSchema(ShopSchema):
    languages: ShopLanguages


class MyShopsResponse(BoilerplateBaseModel):
    shops: List[MyShopSchema]
    is_admin: bool
    can_write: bool


class ShopIp(BoilerplateBaseModel):
    ip: str


class ConfigurationLanguageFieldMenuItems(BoilerplateBaseModel):
    about: str
    cart: str
    checkout: str
    products: str
    contact: str
    policies: str
    terms: str
    privacy_policy: str
    return_policy: str
    website: str
    phone: str
    email: str
    address: str


class ConfigurationLanguageFieldStaticTexts(BoilerplateBaseModel):
    about: str
    terms: str
    privacy_policy: str
    return_policy: str


class ConfigurationLanguageFields(BoilerplateBaseModel):
    language_name: str
    menu_items: ConfigurationLanguageFieldMenuItems
    static_texts: ConfigurationLanguageFieldStaticTexts


class ConfigurationLanguages(BoilerplateBaseModel):
    main: ConfigurationLanguageFields
    alt1: ConfigurationLanguageFields | None = None
    alt2: ConfigurationLanguageFields | None = None


class ConfigurationContact(BoilerplateBaseModel):
    company: str
    website: str | None = None
    phone: PhoneNumberNl
    email: EmailStr
    address: str
    zip_code: str
    city: str
    twitter: str | None = None
    facebook: str | None = None
    instagram: str | None = None
    linkedin: str | None = None
    tiktok: str | None = None


class ConfigurationLegal(BoilerplateBaseModel):
    kvk_number: str | None = None
    btw_number: str | None = None


class Toggles(BoilerplateBaseModel):
    show_new_products: bool = True
    show_featured_products: bool = True
    show_categories: bool = True
    show_shop_name: bool = True
    show_nav_categories: bool = False
    language_alt1_enabled: bool = False
    language_alt2_enabled: bool = False
    product_call_to_action_enabled: bool = False
    enable_stock_on_products: bool = False
    enable_attributes_for_categories: bool = False
    force_unique_product_names: bool = False


class ConfigurationShipping(BoilerplateBaseModel):
    enabled: bool = False
    method: str = "fixed"
    fixed_fee: Money = Decimal("0")
    vat_calculation_enabled: bool = True
    free_shipping_above_enabled: bool = False
    free_shipping_above_amount: Money = Decimal("0")


class ConfigurationOrderStatusMails(BoilerplateBaseModel):
    owner_notification_enabled: bool = True
    owner_notification_email: EmailStr | None = None  # overrides contact.email when set
    copy_enabled: bool = False
    copy_email: EmailStr | None = None  # backup/support archive


class ConfigurationV1(BoilerplateBaseModel):
    short_shop_name: str
    logo: str
    main_banner: str
    alt1_banner: str | None = None
    alt2_banner: str | None = None
    gradient_percentage: int = 75
    languages: ConfigurationLanguages
    google_analytics_id: str | None = None
    contact: ConfigurationContact
    toggles: Toggles
    legal: ConfigurationLegal | None = None
    shipping: ConfigurationShipping | None = None
    order_status_mails: ConfigurationOrderStatusMails | None = None


class ShopTypeName(str, Enum):
    SMALL = "small"
    BUSINESS = "business"


class ShopType(BoilerplateBaseModel):
    max_languages: float
    max_products: float
    stripe_access: bool
    trial_mode: bool
    trial_started: datetime | None = None
    name: ShopTypeName

    @classmethod
    def trial(cls) -> "ShopType":
        """What a new shop runs on until an admin provisions its plan: a one-language trial."""
        return cls(name=ShopTypeName.SMALL, max_languages=1, max_products=0, stripe_access=True, trial_mode=True)


class ShopTypeUpdate(ShopType):
    """Body of the admin shop-type route; its own name keeps ``ShopType`` an output-only schema."""


class ShopConfig(BoilerplateBaseModel):
    config: ConfigurationV1
    config_version: int
    shop_type: ShopType
    stripe_public_key: Optional[str]
    # Provider for one-off checkout payments ("stripe", "mollie"); the storefront
    # needs it up front to know whether to ask for a delivery address itself.
    payment_provider: str = "stripe"


class ShopConfigUpdate(BoilerplateBaseModel):
    config: ConfigurationV1
    config_version: int
