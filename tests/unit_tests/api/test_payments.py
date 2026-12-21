"""Tests for the provider-agnostic payments API.

The Mollie SDK is faked at the ``MollieProvider._get_client`` seam with
objects built from the real ``mollie.api.objects.payment.Payment`` class, so
the provider code is exercised against the SDK's actual object shape. Stripe
is faked at the PaymentIntent level, and its webhooks are signed for real.
"""

import hashlib
import hmac
import json
import time
from copy import deepcopy
from uuid import uuid4

import pytest
import stripe
from mollie.api.objects.payment import Payment as MolliePayment

from server.db import db
from server.db.models import OrderTable, PaymentTable, ProductTable, ShopTable
from server.payments.mollie import MollieProvider
from server.services import stripe_client
from tests.unit_tests.factories.account import make_account, make_account_with_stripe
from tests.unit_tests.factories.categories import make_category
from tests.unit_tests.factories.order import make_pending_order, make_shipping_address
from tests.unit_tests.factories.product import make_product
from tests.unit_tests.factories.shop import make_shop

CHECKOUT_URL = "https://www.mollie.com/checkout/select-method/test123"
RETURN_URL = "https://shop.test/nl/complete/order?payment_id={payment_id}"


class FakeMolliePayments:
    """Stand-in for ``client.payments`` backed by an in-memory dict."""

    def __init__(self):
        self.store = {}
        self.created_payloads = []
        self.idempotency_keys = []
        self.counter = 0

    def create(self, payload, idempotency_key=""):
        self.counter += 1
        self.created_payloads.append(payload)
        self.idempotency_keys.append(idempotency_key)
        payment_id = f"tr_test{self.counter}"
        data = {
            "resource": "payment",
            "id": payment_id,
            "mode": "test",
            "status": "open",
            "amount": payload["amount"],
            "description": payload["description"],
            "metadata": payload.get("metadata"),
            "redirectUrl": payload.get("redirectUrl"),
            "webhookUrl": payload.get("webhookUrl"),
            "_links": {"checkout": {"href": CHECKOUT_URL}},
        }
        self.store[payment_id] = data
        return MolliePayment(data, None)

    def get(self, payment_id):
        return MolliePayment(self.store[payment_id], None)

    def set_status(self, payment_id, status):
        self.store[payment_id]["status"] = status


class FakeMollieClient:
    def __init__(self):
        self.payments = FakeMolliePayments()


@pytest.fixture()
def fake_mollie(monkeypatch):
    client = FakeMollieClient()
    monkeypatch.setattr(MollieProvider, "_get_client", lambda self, shop: client)
    return client


@pytest.fixture()
def mollie_shop():
    shop_id = make_shop(with_config=False, random_shop_name=True)
    shop = db.session.get(ShopTable, shop_id)
    shop.payment_provider = "mollie"
    shop.payment_config = {"mollie": {"api_key": "test_dummy_key"}}
    db.session.commit()
    return shop_id


@pytest.fixture()
def mollie_order(mollie_shop):
    """Order for products that don't exist in the shop: nothing shippable, so no address needed."""
    account_id = make_account(shop_id=mollie_shop, name="payments@test.local")
    order = make_pending_order(
        shop_id=mollie_shop,
        account_id=account_id,
        product_id_1=uuid4(),
        product_id_2=uuid4(),
        total=2.0,
    )
    return {"shop_id": mollie_shop, "order_id": order.id}


@pytest.fixture()
def shippable_mollie_order(mollie_shop):
    account_id = make_account(shop_id=mollie_shop, name="ship@test.local")
    category = make_category(shop_id=mollie_shop)
    p1 = make_product(shop_id=mollie_shop, category_id=category, main_name="Box 1", stock=3, shippable=True)
    p2 = make_product(shop_id=mollie_shop, category_id=category, main_name="Box 2", stock=3, shippable=True)
    shop = db.session.get(ShopTable, mollie_shop)
    shop.config = {"toggles": {"enable_stock_on_products": True}}
    db.session.commit()
    order = make_pending_order(shop_id=mollie_shop, account_id=account_id, product_id_1=p1, product_id_2=p2)
    return {"shop_id": mollie_shop, "order_id": order.id, "p1": p1, "p2": p2}


def create_payment(test_client, shop_id, order_id, return_url=RETURN_URL, **extra):
    return test_client.post(
        f"/shops/{shop_id}/payments/",
        json={"order_id": str(order_id), "return_url": return_url, **extra},
    )


def mollie_webhook(test_client, shop_id, payment_id="tr_test1"):
    return test_client.post(f"/webhooks/payments/mollie/{shop_id}", data={"id": payment_id})


def get_order(order_id) -> OrderTable:
    db.session.expire_all()
    return db.session.get(OrderTable, order_id)


# --- Mollie -----------------------------------------------------------------------------------------------


def test_create_mollie_payment_returns_redirect_session(test_client, fake_mollie, mollie_order):
    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert response.status_code == 201, response.text
    session = response.json()

    assert session["provider"] == "mollie"
    assert session["flow"] == "redirect"
    assert session["redirect_url"] == CHECKOUT_URL
    assert session["status"] == "pending"
    assert session["client_secret"] is None
    assert float(session["amount"]) == 2.0

    # The amount is derived server-side from the order, never client input.
    payload = fake_mollie.payments.created_payloads[0]
    assert payload["amount"] == {"currency": "EUR", "value": "2.00"}
    # The return URL carries the new payment's id so the return page can poll it.
    assert payload["redirectUrl"] == f"https://shop.test/nl/complete/order?payment_id={session['payment_id']}"
    # PUBLIC_BASE_URL is localhost in tests, so no webhookUrl is sent to Mollie.
    assert "webhookUrl" not in payload
    assert fake_mollie.payments.idempotency_keys == [f"payment-{session['payment_id']}"]

    payment = db.session.get(PaymentTable, session["payment_id"])
    assert payment.provider_payment_id == "tr_test1"
    assert payment.status == "pending"
    assert str(payment.order_id) == str(mollie_order["order_id"])


def test_create_mollie_payment_includes_webhook_url_when_public(test_client, fake_mollie, mollie_order, monkeypatch):
    from server.settings import app_settings

    monkeypatch.setattr(app_settings, "PUBLIC_BASE_URL", "https://api.shopvirge.com")
    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert response.status_code == 201, response.text

    payload = fake_mollie.payments.created_payloads[0]
    assert payload["webhookUrl"] == f"https://api.shopvirge.com/webhooks/payments/mollie/{mollie_order['shop_id']}"


def test_mollie_webhook_paid_completes_order(test_client, fake_mollie, mollie_order):
    session = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()

    fake_mollie.payments.set_status("tr_test1", "paid")
    response = mollie_webhook(test_client, mollie_order["shop_id"])
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}

    assert db.session.get(PaymentTable, session["payment_id"]).status == "paid"
    order = get_order(mollie_order["order_id"])
    assert order.status == "complete"
    assert order.completed_at is not None

    # Mollie retries webhooks: a replay must be a harmless no-op.
    completed_at = order.completed_at
    assert mollie_webhook(test_client, mollie_order["shop_id"]).status_code == 200
    order = get_order(mollie_order["order_id"])
    assert order.status == "complete"
    assert order.completed_at == completed_at


def test_mollie_webhook_failed_keeps_order_pending_and_allows_retry(test_client, fake_mollie, mollie_order):
    session = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()

    fake_mollie.payments.set_status("tr_test1", "failed")
    assert mollie_webhook(test_client, mollie_order["shop_id"]).status_code == 200

    assert db.session.get(PaymentTable, session["payment_id"]).status == "failed"
    assert get_order(mollie_order["order_id"]).status == "pending"

    # A failed attempt does not block a retry: a fresh payment is created.
    retry = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert retry.status_code == 201
    assert retry.json()["payment_id"] != session["payment_id"]
    assert retry.json()["redirect_url"] == CHECKOUT_URL


def test_get_payment_syncs_status_from_provider(test_client, fake_mollie, mollie_order):
    """Poll-time sync is the webhook fallback (e.g. local dev, missed webhook)."""
    session = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()
    url = f"/shops/{mollie_order['shop_id']}/payments/{session['payment_id']}"

    pending = test_client.get(url).json()
    assert (pending["status"], pending["order_status"]) == ("pending", "pending")

    fake_mollie.payments.set_status("tr_test1", "paid")
    response = test_client.get(url)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "paid"
    assert body["order_status"] == "complete"


def test_mollie_paid_with_wrong_amount_leaves_order_pending(test_client, fake_mollie, mollie_order):
    create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    fake_mollie.payments.store["tr_test1"]["amount"] = {"currency": "EUR", "value": "0.01"}
    fake_mollie.payments.set_status("tr_test1", "paid")

    assert mollie_webhook(test_client, mollie_order["shop_id"]).status_code == 200
    assert get_order(mollie_order["order_id"]).status == "pending"


def test_shippable_mollie_order_requires_shipping_address(test_client, fake_mollie, shippable_mollie_order):
    ids = shippable_mollie_order
    response = create_payment(test_client, ids["shop_id"], ids["order_id"])
    assert response.status_code == 422
    assert "SHIPPING_ADDRESS_REQUIRED" in response.text
    assert fake_mollie.payments.created_payloads == []


def test_shipping_address_is_validated(test_client, fake_mollie, shippable_mollie_order):
    ids = shippable_mollie_order
    address = make_shipping_address()
    address["address"]["country"] = "Netherlands"
    response = create_payment(test_client, ids["shop_id"], ids["order_id"], shipping_address=address)
    assert response.status_code == 422
    assert fake_mollie.payments.created_payloads == []


def test_shippable_mollie_order_stores_address_and_completes(test_client, fake_mollie, shippable_mollie_order):
    ids = shippable_mollie_order
    address = make_shipping_address()
    address["address"]["country"] = "nl"
    response = create_payment(test_client, ids["shop_id"], ids["order_id"], shipping_address=address)
    assert response.status_code == 201, response.text
    assert get_order(ids["order_id"]).shipping_address["address"]["country"] == "NL"

    fake_mollie.payments.set_status("tr_test1", "paid")
    assert mollie_webhook(test_client, ids["shop_id"]).status_code == 200

    order = get_order(ids["order_id"])
    assert order.status == "complete"
    assert order.shipping_address["name"] == "Alex Example"
    # Stock is deducted exactly once, also when the poll and a webhook replay race in afterwards.
    test_client.get(f"/shops/{ids['shop_id']}/payments/{response.json()['payment_id']}")
    mollie_webhook(test_client, ids["shop_id"])
    db.session.expire_all()
    assert db.session.get(ProductTable, ids["p1"]).stock == 2
    assert db.session.get(ProductTable, ids["p2"]).stock == 2


def test_mollie_webhook_without_id_is_rejected(test_client, fake_mollie, mollie_order):
    response = test_client.post(f"/webhooks/payments/mollie/{mollie_order['shop_id']}", data={})
    assert response.status_code == 400


def test_webhook_unknown_payment_returns_404(test_client, fake_mollie, mollie_order):
    fake_mollie.payments.store["tr_unknown"] = {"resource": "payment", "id": "tr_unknown", "status": "paid"}
    assert mollie_webhook(test_client, mollie_order["shop_id"], "tr_unknown").status_code == 404


def test_webhook_unknown_provider_returns_404(test_client, mollie_order):
    response = test_client.post(f"/webhooks/payments/adyen/{mollie_order['shop_id']}", data={"id": "tr_test1"})
    assert response.status_code == 404


def test_create_payment_for_completed_order_conflicts(test_client, fake_mollie, mollie_order):
    order = db.session.get(OrderTable, mollie_order["order_id"])
    order.status = "complete"
    db.session.commit()

    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert response.status_code == 409


def test_create_payment_for_other_shops_order_is_404(test_client, fake_mollie, mollie_order):
    other_shop = make_shop(with_config=False, random_shop_name=True)
    response = create_payment(test_client, other_shop, mollie_order["order_id"])
    assert response.status_code == 404


def test_return_url_must_be_http(test_client, fake_mollie, mollie_order):
    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"], return_url="javascript:x")
    assert response.status_code == 422


def test_shop_config_exposes_payment_provider(test_client):
    shop_id = make_shop(with_config=True, random_shop_name=True)
    assert test_client.get(f"/shops/config/{shop_id}").json()["payment_provider"] == "stripe"
    db.session.get(ShopTable, shop_id).payment_provider = "mollie"
    db.session.commit()
    response = test_client.get(f"/shops/config/{shop_id}")
    assert response.status_code == 200, response.text
    assert response.json()["payment_provider"] == "mollie"


# --- Stripe -----------------------------------------------------------------------------------------------


WEBHOOK_SECRET = "whsec_test_payments"


@pytest.fixture()
def stripe_order(monkeypatch):
    shop_id = make_shop(with_config=False, random_shop_name=True)
    shop = db.session.get(ShopTable, shop_id)
    shop.stripe_secret_key = "sk_test_dummy"
    shop.stripe_public_key = "pk_test_dummy"
    shop.payment_config = {"stripe": {"webhook_secret": WEBHOOK_SECRET}}
    db.session.commit()
    account_id = make_account_with_stripe(shop_id, name="stripe@test.local")
    category = make_category(shop_id=shop_id)
    p1 = make_product(shop_id=shop_id, category_id=category, main_name="Box 1", shippable=True)
    p2 = make_product(shop_id=shop_id, category_id=category, main_name="Box 2", shippable=True)
    order = make_pending_order(shop_id=shop_id, account_id=account_id, product_id_1=p1, product_id_2=p2, total=2.0)
    monkeypatch.setattr(stripe_client, "configure_for_shop", lambda shop: None)

    intents = {}
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        intent = {
            "id": "pi_test1",
            "object": "payment_intent",
            "status": "requires_payment_method",
            "client_secret": "pi_test1_secret",
            "customer": kwargs["customer"],
            "amount": kwargs["amount"],
            "amount_received": 0,
            "currency": kwargs["currency"],
            "shipping": None,
            "metadata": kwargs["metadata"],
        }
        intents[intent["id"]] = intent
        return deepcopy(intent)

    monkeypatch.setattr(stripe.PaymentIntent, "create", fake_create)
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve", lambda intent_id, **kwargs: deepcopy(intents[intent_id]))
    return {"shop_id": shop_id, "order_id": order.id, "intents": intents, "created": created}


def succeed(intent: dict) -> None:
    intent.update(status="succeeded", amount_received=intent["amount"], shipping=make_shipping_address())


def signed_stripe_webhook(test_client, shop_id, event: dict):
    payload = json.dumps(event)
    timestamp = int(time.time())
    signature = hmac.new(WEBHOOK_SECRET.encode(), f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()
    return test_client.post(
        f"/webhooks/payments/stripe/{shop_id}",
        content=payload,
        headers={"stripe-signature": f"t={timestamp},v1={signature}", "content-type": "application/json"},
    )


def test_create_stripe_payment_returns_client_confirmation_session(test_client, stripe_order):
    response = create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"])
    assert response.status_code == 201, response.text
    session = response.json()

    assert session["provider"] == "stripe"
    assert session["flow"] == "client_confirmation"
    assert session["client_secret"] == "pi_test1_secret"
    assert session["publishable_key"] == "pk_test_dummy"
    assert session["redirect_url"] is None

    # Same intent arguments as the legacy /stripe/ route: amount from the order, the account's customer,
    # and the shared idempotency key.
    (kwargs,) = stripe_order["created"]
    assert kwargs["amount"] == 200
    assert kwargs["currency"] == "eur"
    assert kwargs["customer"] == "cus_test_123"
    assert kwargs["idempotency_key"] == f"order-{stripe_order['order_id']}-cus_test_123"
    order = get_order(stripe_order["order_id"])
    assert order.stripe_payment_intent_id == "pi_test1"
    # Raw keeps no client secret.
    assert "client_secret" not in db.session.get(PaymentTable, session["payment_id"]).raw


def test_repeated_stripe_checkout_reuses_the_payment(test_client, stripe_order):
    first = create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"]).json()
    second = create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"])
    assert second.status_code == 201, second.text
    assert second.json()["payment_id"] == first["payment_id"]
    assert len(stripe_order["created"]) == 1
    assert db.session.query(PaymentTable).filter(PaymentTable.order_id == stripe_order["order_id"]).count() == 1


def test_stripe_signed_webhook_completes_order_with_shipping_snapshot(test_client, stripe_order):
    create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"])
    intent = stripe_order["intents"]["pi_test1"]
    succeed(intent)

    event = {"id": "evt_1", "object": "event", "type": "payment_intent.succeeded", "data": {"object": intent}}
    response = signed_stripe_webhook(test_client, stripe_order["shop_id"], event)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}

    order = get_order(stripe_order["order_id"])
    assert order.status == "complete"
    assert order.shipping_address["address"]["city"] == "Amsterdam"


def test_stripe_webhook_with_bad_signature_is_rejected(test_client, stripe_order):
    response = test_client.post(
        f"/webhooks/payments/stripe/{stripe_order['shop_id']}",
        content=b"{}",
        headers={"stripe-signature": "t=1,v1=bad"},
    )
    assert response.status_code == 400


def test_stripe_paid_without_shipping_for_shippable_order_stays_pending(test_client, stripe_order):
    session = create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"]).json()
    intent = stripe_order["intents"]["pi_test1"]
    succeed(intent)
    intent["shipping"] = None

    body = test_client.get(f"/shops/{stripe_order['shop_id']}/payments/{session['payment_id']}").json()
    assert body["status"] == "paid"
    assert body["order_status"] == "pending"


def test_stripe_poll_completes_order(test_client, stripe_order):
    session = create_payment(test_client, stripe_order["shop_id"], stripe_order["order_id"]).json()
    succeed(stripe_order["intents"]["pi_test1"])

    body = test_client.get(f"/shops/{stripe_order['shop_id']}/payments/{session['payment_id']}").json()
    assert (body["status"], body["order_status"]) == ("paid", "complete")
    assert get_order(stripe_order["order_id"]).shipping_address["name"] == "Alex Example"


def test_create_payment_unconfigured_stripe_shop_is_400(test_client):
    """Default provider is stripe; a shop without a secret key gets a clean 400."""
    shop_id = make_shop(with_config=False, random_shop_name=True)
    account_id = make_account(shop_id=shop_id, name="stripe@test.local")
    order = make_pending_order(shop_id=shop_id, account_id=account_id, product_id_1=uuid4(), product_id_2=uuid4())
    response = create_payment(test_client, shop_id, order.id)
    assert response.status_code == 400
    assert db.session.query(PaymentTable).filter(PaymentTable.order_id == order.id).count() == 0
