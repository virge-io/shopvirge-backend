"""Opt-in behaviour added for the ShopVirge Community Edition.

Every setting tested here defaults to off; the default behaviour is covered by the existing suites.
"""

from datetime import date, timedelta
from http import HTTPStatus

import pytest

from server.db import ProductTable, db
from server.services.s3 import s3_kwargs
from server.settings import app_settings
from server.utils.json import json_dumps


@pytest.fixture
def single_shop(shop, monkeypatch):
    monkeypatch.setattr(app_settings, "SINGLE_SHOP_ID", str(shop))
    return shop


def test_single_shop_lists_only_that_shop(test_client, single_shop):
    response = test_client.get("/shops")
    assert response.status_code == HTTPStatus.OK
    assert [s["id"] for s in response.json()] == [str(single_shop)]
    assert response.headers["Content-Range"] == "shops 0-0/1"


def test_single_shop_my_shops(test_client, single_shop):
    response = test_client.get("/shops/my-shops")
    assert response.status_code == HTTPStatus.OK
    assert [s["id"] for s in response.json()["shops"]] == [str(single_shop)]


def test_single_shop_refuses_shop_creation(test_client, single_shop):
    body = {
        "name": "Another",
        "description": "x",
        "vat_standard": 21,
        "vat_lower_1": 9,
        "vat_lower_2": 0,
        "vat_lower_3": 0,
        "vat_special": 0,
        "vat_zero": 0,
    }
    response = test_client.post("/shops", content=json_dumps(body))
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_multi_shop_is_default(test_client, shop):
    assert app_settings.SINGLE_SHOP_ID is None
    assert len(test_client.get("/shops").json()) == 2


def test_catalogue_exposes_stable_ids(test_client, shop_with_config, product):
    prices = test_client.get(f"/shops/{shop_with_config}/prices/?lang=main").json()
    item = prices[0]
    db_product = db.session.get(ProductTable, product)
    assert item["category_id"] == str(db_product.category_id)
    assert item["tag_ids"] == []
    assert item["attribute_option_ids"] == []
    assert item["modified_at"] is not None


def test_product_list_price_filter(test_client, shop_with_config, product):
    db_product = db.session.get(ProductTable, product)
    price = float(db_product.price)
    url = f"/shops/{shop_with_config}/products/"
    assert len(test_client.get(url, params={"price_min": price}).json()) == 1
    assert len(test_client.get(url, params={"price_min": price + 1}).json()) == 0
    assert len(test_client.get(url, params={"price_max": price - 1}).json()) == 0


def test_product_list_modified_filter(test_client, shop_with_config, product):
    url = f"/shops/{shop_with_config}/products/"
    today = date.today()
    assert len(test_client.get(url, params={"modified_from": str(today - timedelta(days=1))}).json()) == 1
    assert len(test_client.get(url, params={"modified_to": str(today - timedelta(days=2))}).json()) == 0


def test_s3_defaults_unchanged(monkeypatch):
    monkeypatch.setattr(app_settings, "S3_ENDPOINT_URL", None)
    monkeypatch.setattr(app_settings, "S3_PUBLIC_ENDPOINT_URL", None)
    kwargs = s3_kwargs("a", "b")
    assert kwargs == {"aws_access_key_id": "a", "aws_secret_access_key": "b", "region_name": app_settings.S3_REGION}


def test_s3_compatible_endpoint(monkeypatch):
    monkeypatch.setattr(app_settings, "S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setattr(app_settings, "S3_PUBLIC_ENDPOINT_URL", "http://localhost:9000")
    assert s3_kwargs("a", "b")["endpoint_url"] == "http://minio:9000"
    assert s3_kwargs("a", "b", public=True)["endpoint_url"] == "http://localhost:9000"
    assert s3_kwargs("a", "b")["config"].s3 == {"addressing_style": "path"}


def test_public_catalog_categories(test_client, shop_with_categories):
    # The tests run with an authenticated principal; posture (no guard) is covered by test_router_posture.
    response = test_client.get(f"/shops/{shop_with_categories}/catalog/categories")
    assert response.status_code == HTTPStatus.OK
    names = [c["translation"]["main_name"] for c in response.json()]
    assert len(names) == 2


def test_public_catalog_categories_unknown_shop(test_client):
    response = test_client.get("/shops/00000000-0000-0000-0000-000000000000/catalog/categories")
    assert response.status_code == HTTPStatus.NOT_FOUND


def test_demo_catalog_seed(test_client, monkeypatch):
    from uuid import uuid4

    from scripts import seed_demo_catalog as seed

    monkeypatch.setattr(app_settings, "S3_ENDPOINT_URL", None)
    monkeypatch.setattr(app_settings, "S3_BUCKET_UPLOAD_ACCESS_KEY_ID", None)
    shop_id = uuid4()
    assert seed.ensure_shop(shop_id) is True
    assert seed.ensure_shop(shop_id) is False
    seed.seed_catalogue(test_client, shop_id)
    assert seed.shop_has_products(shop_id)

    prices = test_client.get(f"/shops/{shop_id}/prices/?lang=alt1").json()
    # One demo product is out of stock and hidden by the stock toggle.
    assert len(prices) == len(seed.PRODUCTS) - 1
    assert {p["category"] for p in prices} == {"Rugzakken", "Kleding", "Kamperen"}
    assert all(p["category_id"] for p in prices)
    assert any(p["tag_ids"] and p["attribute_option_ids"] for p in prices)
