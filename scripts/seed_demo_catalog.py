#!/usr/bin/env python3
# Copyright 2026 The ShopVirge authors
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
"""Seed a shop with a small bilingual (EN/NL) demo catalogue.

Used by the ShopVirge Community Edition docker compose stack, but works against any database:

    PYTHONPATH=. python scripts/seed_demo_catalog.py --shop-id <uuid> --if-empty

* Creates the shop (with an EN/NL storefront configuration) when it does not exist yet.
* Creates categories, tags, attributes and products through the regular API routes, so
  validation, translations and revisions behave exactly as in production.
* Uploads generated product images to S3 when storage is configured (S3_ENDPOINT_URL or AWS
  credentials); otherwise products are created without images. On an S3-compatible endpoint the
  image bucket (with CORS for browser uploads) is created when missing.
* ``--if-empty`` makes it idempotent: nothing happens when the shop already has products.

Optional environment: ``DEMO_STRIPE_PUBLIC_KEY`` / ``DEMO_STRIPE_SECRET_KEY`` (Stripe test keys) are
stored on a newly created shop so the storefront checkout works out of the box.
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import zlib
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.api import api_router
from server.db import db, init_database
from server.db.database import DBSessionMiddleware
from server.schemas.shop import ConfigurationV1, ShopType
from server.security import Principal, current_principal
from server.settings import app_settings

DEFAULT_SHOP_ID = UUID("51799a20-6a7c-4867-9545-fed56051a203")


def say(message: str, *, err: bool = False) -> None:
    print(message, file=sys.stderr if err else sys.stdout)  # noqa: T201 -- CLI output


MENU_EN = {
    "about": "About",
    "cart": "Cart",
    "checkout": "Checkout",
    "products": "Products",
    "contact": "Contact",
    "policies": "Policies",
    "terms": "Terms",
    "privacy_policy": "Privacy policy",
    "return_policy": "Return policy",
    "website": "Website",
    "phone": "Phone",
    "email": "Email",
    "address": "Address",
}
MENU_NL = {
    "about": "Over ons",
    "cart": "Winkelwagen",
    "checkout": "Afrekenen",
    "products": "Producten",
    "contact": "Contact",
    "policies": "Beleid",
    "terms": "Voorwaarden",
    "privacy_policy": "Privacybeleid",
    "return_policy": "Retourbeleid",
    "website": "Website",
    "phone": "Telefoon",
    "email": "E-mail",
    "address": "Adres",
}

LOREM_EN = (
    "These are demo terms for the ShopVirge Community Edition. Replace them in the back-office under "
    "Settings → Texts before you open your shop. Orders are processed within two working days."
)
LOREM_NL = (
    "Dit zijn demovoorwaarden voor de ShopVirge Community Edition. Vervang ze in de back-office onder "
    "Instellingen → Teksten voordat je de winkel opent. Bestellingen worden binnen twee werkdagen verwerkt."
)


def shop_config() -> dict[str, Any]:
    raw = {
        "short_shop_name": "Virge Outdoor",
        "logo": "",
        "main_banner": "",
        "languages": {
            "main": {
                "language_name": "English",
                "menu_items": MENU_EN,
                "static_texts": {
                    "about": "## Gear for every trail\n\nVirge Outdoor is the demo shop of the **ShopVirge Community "
                    "Edition**. Everything you see is managed in the back-office.",
                    "terms": LOREM_EN,
                    "privacy_policy": LOREM_EN,
                    "return_policy": LOREM_EN,
                },
            },
            "alt1": {
                "language_name": "Dutch",
                "menu_items": MENU_NL,
                "static_texts": {
                    "about": "## Uitrusting voor elk pad\n\nVirge Outdoor is de demowinkel van de **ShopVirge "
                    "Community Edition**. Alles wat je ziet beheer je in de back-office.",
                    "terms": LOREM_NL,
                    "privacy_policy": LOREM_NL,
                    "return_policy": LOREM_NL,
                },
            },
        },
        "contact": {
            "company": "Virge Outdoor (demo)",
            "website": "https://shopvirge.com",
            "phone": "+31 20 123 4567",
            "email": "shop@example.com",
            "address": "Demostraat 1",
            "zip_code": "1011 AA",
            "city": "Amsterdam",
            "instagram": "https://instagram.com/shopvirge",
        },
        "toggles": {
            "show_new_products": True,
            "show_featured_products": True,
            "show_categories": True,
            "show_shop_name": True,
            "show_nav_categories": True,
            "language_alt1_enabled": True,
            "language_alt2_enabled": False,
            "enable_stock_on_products": True,
            "enable_attributes_for_categories": True,
        },
        "shipping": {
            "enabled": True,
            "method": "fixed",
            "fixed_fee": 4.95,
            "free_shipping_above_enabled": True,
            "free_shipping_above_amount": 75,
        },
    }
    return ConfigurationV1.model_validate(raw).model_dump(mode="json", exclude_none=True)


# (key, EN name, NL name, EN description, NL description, colour)
CATEGORIES = [
    (
        "backpacks",
        "Backpacks",
        "Rugzakken",
        "Packs for day hikes and long trips.",
        "Rugzakken voor dagtochten en lange reizen.",
        "#2f6f4f",
    ),
    ("apparel", "Apparel", "Kleding", "Layers for every season.", "Laagjes voor elk seizoen.", "#3b5b92"),
    ("camping", "Camping", "Kamperen", "Sleep well under the stars.", "Lekker slapen onder de sterren.", "#a0522d"),
]

TAGS = [
    ("sale", "Sale", "Uitverkoop"),
    ("eco", "Eco", "Duurzaam"),
    ("bestseller", "Bestseller", "Bestseller"),
    ("lightweight", "Lightweight", "Lichtgewicht"),
]

ATTRIBUTES = [
    ("color", None, "Colour", "Kleur", ["green", "blue", "black", "orange"]),
    ("size", None, "Size", "Maat", ["S", "M", "L", "XL"]),
    ("volume", "L", "Volume", "Inhoud", ["20", "35", "50"]),
]

# (sku, category, EN name, NL name, EN short, NL short, price ex VAT, stock, featured, new, tags, options, rgb)
PRODUCTS = [
    (
        "BP-DAY-20",
        "backpacks",
        "Daypack 20",
        "Dagrugzak 20",
        "Light daypack with hydration sleeve.",
        "Lichte dagrugzak met drinkzak-vak.",
        49.50,
        25,
        True,
        False,
        ["bestseller", "lightweight"],
        ["color:green", "volume:20"],
        (47, 111, 79),
    ),
    (
        "BP-TREK-50",
        "backpacks",
        "Trekking Pack 50",
        "Trekkingrugzak 50",
        "Adjustable back system for multi-day trips.",
        "Verstelbaar rugsysteem voor meerdaagse tochten.",
        149.00,
        8,
        True,
        True,
        ["eco"],
        ["color:blue", "volume:50"],
        (59, 91, 146),
    ),
    (
        "BP-CITY-35",
        "backpacks",
        "City Commuter 35",
        "Stadsrugzak 35",
        "Waterproof roll-top for the daily ride.",
        "Waterdichte rolltop voor elke dag.",
        89.00,
        0,
        False,
        False,
        ["sale"],
        ["color:black", "volume:35"],
        (40, 40, 40),
    ),
    (
        "AP-SHELL",
        "apparel",
        "Storm Shell Jacket",
        "Storm regenjas",
        "Breathable 3-layer rain jacket.",
        "Ademende 3-laags regenjas.",
        179.00,
        12,
        True,
        False,
        ["bestseller"],
        ["color:orange", "size:M"],
        (214, 110, 40),
    ),
    (
        "AP-FLEECE",
        "apparel",
        "Grid Fleece",
        "Grid fleece",
        "Warm mid layer made from recycled yarn.",
        "Warme tussenlaag van gerecycled garen.",
        69.00,
        30,
        False,
        True,
        ["eco"],
        ["color:green", "size:L"],
        (90, 130, 90),
    ),
    (
        "AP-TEE",
        "apparel",
        "Merino Tee",
        "Merino shirt",
        "Odour resistant merino wool T-shirt.",
        "Geurresistent T-shirt van merinowol.",
        54.00,
        40,
        False,
        False,
        ["lightweight", "eco"],
        ["color:blue", "size:S"],
        (80, 110, 170),
    ),
    (
        "AP-PANTS",
        "apparel",
        "Trail Pants",
        "Trailbroek",
        "Stretchy pants with zip-off legs.",
        "Rekbare broek met afritsbare pijpen.",
        79.00,
        3,
        False,
        True,
        ["sale"],
        ["color:black", "size:XL"],
        (60, 60, 70),
    ),
    (
        "CA-TENT2",
        "camping",
        "Ridge Tent 2P",
        "Ridge tent 2P",
        "Freestanding two person tent, 1.9 kg.",
        "Vrijstaande tweepersoonstent, 1,9 kg.",
        289.00,
        5,
        True,
        True,
        ["lightweight", "bestseller"],
        ["color:orange"],
        (200, 120, 60),
    ),
    (
        "CA-BAG",
        "camping",
        "Down Sleeping Bag",
        "Donzen slaapzak",
        "Comfort rating -5 °C, responsibly sourced down.",
        "Comfortgrens -5 °C, verantwoord dons.",
        219.00,
        10,
        False,
        False,
        ["eco"],
        ["color:blue", "size:L"],
        (70, 90, 150),
    ),
    (
        "CA-MAT",
        "camping",
        "Air Mat",
        "Luchtmatras",
        "Insulated sleeping mat, packs small.",
        "Geïsoleerde slaapmat, klein in te pakken.",
        99.00,
        15,
        False,
        False,
        ["lightweight"],
        ["color:green"],
        (100, 150, 100),
    ),
    (
        "CA-STOVE",
        "camping",
        "Pocket Stove",
        "Zakbrander",
        "Boils a litre of water in three minutes.",
        "Kookt een liter water in drie minuten.",
        39.00,
        50,
        False,
        True,
        [],
        [],
        (150, 150, 150),
    ),
    (
        "CA-MUG",
        "camping",
        "Titanium Mug",
        "Titanium mok",
        "450 ml, weighs only 70 g.",
        "450 ml, weegt maar 70 g.",
        24.95,
        60,
        False,
        False,
        ["lightweight"],
        [],
        (180, 180, 190),
    ),
]


def png(rgb: tuple[int, int, int], size: int = 800) -> bytes:
    """A diagonal gradient PNG, generated with the standard library only."""
    r0, g0, b0 = rgb
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            t = (x + y) / (2 * size)
            rows += bytes(
                (int(r0 + (255 - r0) * t * 0.6), int(g0 + (255 - g0) * t * 0.6), int(b0 + (255 - b0) * t * 0.6))
            )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + chunk(b"IEND", b"")
    )


def upload_image(shop_id: UUID, name: str, data: bytes) -> str | None:
    """Store an image in the upload bucket; returns the key or None when storage is not configured."""
    if not (app_settings.S3_ENDPOINT_URL or app_settings.S3_BUCKET_UPLOAD_ACCESS_KEY_ID):
        return None
    from server.services.s3 import s3_client

    key = f"{shop_id}/{name}"
    client = s3_client(app_settings.S3_BUCKET_UPLOAD_ACCESS_KEY_ID, app_settings.S3_BUCKET_UPLOAD_SECRET_ACCESS_KEY)
    try:
        client.put_object(Bucket=app_settings.S3_BUCKET_UPLOAD_IMAGES_NAME, Key=key, Body=data, ContentType="image/png")
    except Exception as exc:  # noqa: BLE001 - seeding must not fail on optional images
        say(f"  ! image upload skipped ({exc})", err=True)
        return None
    return key


def ensure_bucket() -> None:
    """Create the image bucket on an S3-compatible endpoint (local stacks). Never touches AWS."""
    if not app_settings.S3_ENDPOINT_URL:
        return
    from server.services.s3 import s3_client

    bucket = app_settings.S3_BUCKET_UPLOAD_IMAGES_NAME
    client = s3_client(app_settings.S3_BUCKET_UPLOAD_ACCESS_KEY_ID, app_settings.S3_BUCKET_UPLOAD_SECRET_ACCESS_KEY)
    try:
        client.head_bucket(Bucket=bucket)
    except Exception:  # noqa: BLE001 - missing bucket or no permission; try to create it
        client.create_bucket(Bucket=bucket)
        say(f"Created bucket {bucket}")
    # The back-office uploads straight from the browser with a presigned POST.
    client.put_bucket_cors(
        Bucket=bucket,
        CORSConfiguration={
            "CORSRules": [{"AllowedOrigins": ["*"], "AllowedMethods": ["GET", "POST", "PUT"], "AllowedHeaders": ["*"]}]
        },
    )


def ensure_shop(shop_id: UUID) -> bool:
    """Create the shop if needed. Returns True when it was created."""
    from server.db import models

    if db.session.get(models.ShopTable, shop_id):
        return False
    db.session.add(
        models.ShopTable(
            id=shop_id,
            name="Virge Outdoor",
            description="ShopVirge Community Edition demo shop",
            stripe_public_key=os.environ.get("DEMO_STRIPE_PUBLIC_KEY") or None,
            stripe_secret_key=os.environ.get("DEMO_STRIPE_SECRET_KEY") or None,
            vat_standard=21,
            vat_lower_1=9,
            vat_lower_2=0,
            vat_lower_3=0,
            vat_special=0,
            vat_zero=0,
            config=shop_config(),
            config_version=1,
            shop_type=ShopType.trial().model_dump(mode="json", exclude_none=True),
        )
    )
    db.session.commit()
    return True


def client() -> TestClient:
    app = FastAPI()
    app.include_router(api_router)
    app.add_middleware(DBSessionMiddleware, database=db)
    app.dependency_overrides[current_principal] = lambda: Principal(kind="m2m", subject="seed-demo-catalog")
    return TestClient(app, raise_server_exceptions=True)


def check(response, what: str) -> Any:
    if response.status_code >= 300:
        raise SystemExit(f"Seeding failed while creating {what}: {response.status_code} {response.text}")
    return response.json() if response.content else None


def seed_catalogue(api: TestClient, shop_id: UUID) -> None:
    base = f"/shops/{shop_id}"

    categories: dict[str, str] = {}
    for order, (key, en, nl, den, dnl, color) in enumerate(CATEGORIES):
        image = upload_image(shop_id, f"category-{key}.png", png(tuple(int(color[i : i + 2], 16) for i in (1, 3, 5))))  # type: ignore[arg-type]
        body = {
            "shop_id": str(shop_id),
            "color": color,
            "order_number": order,
            "main_image": image,
            "translation": {"main_name": en, "main_description": den, "alt1_name": nl, "alt1_description": dnl},
        }
        categories[key] = check(api.post(f"{base}/categories/", json=body), f"category {key}")["id"]
    say(f"  categories: {len(categories)}")

    tags: dict[str, str] = {}
    for key, en, nl in TAGS:
        body = {"shop_id": str(shop_id), "name": key, "translation": {"main_name": en, "alt1_name": nl}}
        tags[key] = check(api.post(f"{base}/tags/", json=body), f"tag {key}")["id"]
    say(f"  tags: {len(tags)}")

    options: dict[str, str] = {}
    for key, unit, en, nl, values in ATTRIBUTES:
        body = {"name": key, "unit": unit, "translation": {"main_name": en, "alt1_name": nl}}
        attribute_id = check(api.post(f"{base}/attributes/", json=body), f"attribute {key}")["id"]
        for value in values:
            option = check(
                api.post(f"{base}/attribute-options/", json={"attribute_id": attribute_id, "value_key": value}),
                f"option {key}:{value}",
            )
            options[f"{key}:{value}"] = option["id"]
    say(f"  attributes: {len(ATTRIBUTES)} ({len(options)} options)")

    for order, (sku, cat, en, nl, sen, snl, price, stock, featured, new, tag_keys, option_keys, rgb) in enumerate(
        PRODUCTS
    ):
        image = upload_image(shop_id, f"{sku.lower()}.png", png(rgb))
        body = {
            "shop_id": str(shop_id),
            "category_id": categories[cat],
            "sku": sku,
            "price": price,
            "tax_category": "vat_standard",
            "stock": stock,
            "max_one": False,
            "shippable": True,
            "featured": featured,
            "new_product": new,
            "order_number": order,
            "image_1": image,
            "translation": {
                "main_name": en,
                "main_description_short": sen,
                "main_description": f"{sen}\n\n- Demo product of the ShopVirge Community Edition\n- Edit me in the back-office",
                "alt1_name": nl,
                "alt1_description_short": snl,
                "alt1_description": f"{snl}\n\n- Demoproduct van de ShopVirge Community Edition\n- Pas me aan in de back-office",
            },
        }
        product_id = check(api.post(f"{base}/products/", json=body), f"product {sku}")["id"]
        for tag in tag_keys:
            check(
                api.post(
                    f"{base}/products-to-tags/",
                    json={"shop_id": str(shop_id), "product_id": product_id, "tag_id": tags[tag]},
                ),
                f"tag link {sku}/{tag}",
            )
        if option_keys:
            check(
                api.post(
                    f"{base}/product-attribute-values/{product_id}",
                    json={"option_ids": [options[o] for o in option_keys]},
                ),
                f"attributes {sku}",
            )
    say(f"  products: {len(PRODUCTS)}")


def shop_has_products(shop_id: UUID) -> bool:
    from server.db import models

    return db.session.query(models.ProductTable).filter_by(shop_id=shop_id).count() > 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--shop-id",
        type=UUID,
        default=UUID(os.environ.get("SINGLE_SHOP_ID") or str(DEFAULT_SHOP_ID)),
        help="shop to seed (default: $SINGLE_SHOP_ID, else the demo shop id)",
    )
    parser.add_argument("--if-empty", action="store_true", help="do nothing when the shop already has products")
    args = parser.parse_args()

    init_database(app_settings)
    ensure_bucket()
    api = client()
    with api:
        # The DB session is request scoped; open one for the direct model work as well.
        with db.database_scope():
            created = ensure_shop(args.shop_id)
            say(f"Shop {args.shop_id}: {'created' if created else 'exists'}")
            if args.if_empty and shop_has_products(args.shop_id):
                say("Shop already has products; nothing to seed (--if-empty).")
                return
        seed_catalogue(api, args.shop_id)
    say("Demo catalogue ready.")


if __name__ == "__main__":
    main()
