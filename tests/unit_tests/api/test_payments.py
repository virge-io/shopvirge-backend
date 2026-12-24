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
from types import SimpleNamespace
from uuid import uuid4

import pytest
import stripe
from mollie.api.objects.payment import Payment as MolliePayment

from server.db import db
from server.db.models import OrderTable, PaymentTable, ProductTable, ShopTable
from server.payments.base import PaymentProviderNotConfigured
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
            # Mollie decides per payment method; tests opt in with set_cancelable().
            "isCancelable": False,
            "_links": {"checkout": {"href": CHECKOUT_URL}},
        }
        self.store[payment_id] = data
        return MolliePayment(data, None)

    def get(self, payment_id):
        return MolliePayment(self.store[payment_id], None)

    def set_status(self, payment_id, status):
        self.store[payment_id]["status"] = status

    def set_cancelable(self, payment_id, cancelable=True):
        self.store[payment_id]["isCancelable"] = cancelable

    def delete(self, payment_id, idempotency_key=""):
        """Mollie's cancel: only for a cancelable payment."""
        assert self.store[payment_id]["isCancelable"], f"{payment_id} is not cancelable"
        self.store[payment_id].update(status="canceled", isCancelable=False)
        return MolliePayment(self.store[payment_id], None)


class FakeMollieClient:
    def __init__(self):
        self.payments = FakeMolliePayments()


@pytest.fixture()
def fake_mollie(monkeypatch):
    client = FakeMollieClient()

    def get_client(self, shop):
        # Like the real client factory: no api_key in payment_config["mollie"], no client.
        if not shop.provider_config("mollie").get("api_key"):
            raise PaymentProviderNotConfigured(f"Shop {shop.shop_id} has no Mollie api_key")
        return client

    monkeypatch.setattr(MollieProvider, "_get_client", get_client)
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
def fake_stripe(monkeypatch):
    """PaymentIntents in memory: ``pi_test1``, ``pi_test2``, ... in creation order."""
    monkeypatch.setattr(stripe_client, "configure_for_shop", lambda shop: None)

    intents = {}
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        intent_id = f"pi_test{len(created)}"
        intent = {
            "id": intent_id,
            "object": "payment_intent",
            "status": "requires_payment_method",
            "client_secret": f"{intent_id}_secret",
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

    canceled = []

    def fake_cancel(intent_id, **kwargs):
        canceled.append(intent_id)
        intents[intent_id]["status"] = "canceled"
        return deepcopy(intents[intent_id])

    monkeypatch.setattr(stripe.PaymentIntent, "cancel", fake_cancel)
    return {"intents": intents, "created": created, "canceled": canceled}


@pytest.fixture()
def stripe_order(fake_stripe):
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
    return {"shop_id": shop_id, "order_id": order.id, **fake_stripe}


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


# --- Provider selection and switching ---------------------------------------------------------------------
#
# A shop has one ``payment_provider`` for new payments, but a payment row remembers its own provider: webhooks
# name it in the URL and the status poll reads it from the row. So switching a shop only affects payments
# started after the switch, as long as the old provider's credentials stay in place.


@pytest.fixture()
def dual_shop(fake_mollie, fake_stripe):
    """A shop holding credentials for both providers; tests pick ``payment_provider``."""
    shop_id = make_shop(with_config=False, random_shop_name=True)
    shop = db.session.get(ShopTable, shop_id)
    shop.stripe_secret_key = "sk_test_dummy"
    shop.stripe_public_key = "pk_test_dummy"
    shop.payment_config = {
        "mollie": {"api_key": "test_dummy_key"},
        "stripe": {"webhook_secret": WEBHOOK_SECRET},
    }
    db.session.commit()
    account_id = make_account_with_stripe(shop_id, name="dual@test.local")
    return {"shop_id": shop_id, "account_id": account_id, "mollie": fake_mollie, **fake_stripe}


def set_provider(shop_id, provider: str) -> None:
    db.session.get(ShopTable, shop_id).payment_provider = provider
    db.session.commit()


def new_order(shop, customer_order_id=1) -> OrderTable:
    """Order for products the shop doesn't hold: nothing shippable, so neither provider needs an address."""
    return make_pending_order(
        shop_id=shop["shop_id"],
        account_id=shop["account_id"],
        product_id_1=uuid4(),
        product_id_2=uuid4(),
        customer_order_id=customer_order_id,
    )


def stripe_succeeded_event(intent: dict) -> dict:
    return {"id": "evt_switch", "object": "event", "type": "payment_intent.succeeded", "data": {"object": intent}}


@pytest.mark.parametrize(
    "provider, flow, used, unused",
    [("stripe", "client_confirmation", "stripe", "mollie"), ("mollie", "redirect", "mollie", "stripe")],
)
def test_only_the_configured_provider_is_used_when_both_are_configured(
    test_client, dual_shop, provider, flow, used, unused
):
    set_provider(dual_shop["shop_id"], provider)
    order = new_order(dual_shop)

    response = create_payment(test_client, dual_shop["shop_id"], order.id)
    assert response.status_code == 201, response.text
    session = response.json()
    assert (session["provider"], session["flow"]) == (provider, flow)
    assert db.session.get(PaymentTable, session["payment_id"]).provider == provider

    calls = {"stripe": len(dual_shop["created"]), "mollie": len(dual_shop["mollie"].payments.created_payloads)}
    assert calls[used] == 1
    assert calls[unused] == 0


@pytest.mark.parametrize("old, new", [("stripe", "mollie"), ("mollie", "stripe")])
def test_switching_provider_applies_to_new_payments(test_client, dual_shop, old, new):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, old)
    before = create_payment(test_client, shop_id, new_order(dual_shop, customer_order_id=1).id).json()

    set_provider(shop_id, new)
    after = create_payment(test_client, shop_id, new_order(dual_shop, customer_order_id=2).id).json()

    assert before["provider"] == old
    assert after["provider"] == new
    assert len(dual_shop["created"]) == 1
    assert len(dual_shop["mollie"].payments.created_payloads) == 1
    # The earlier attempt keeps its provider on the row.
    assert db.session.get(PaymentTable, before["payment_id"]).provider == old


@pytest.mark.parametrize("via", ["webhook", "poll"])
def test_stripe_payment_started_before_switching_to_mollie_completes_through_stripe(test_client, dual_shop, via):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "stripe")
    order = new_order(dual_shop)
    session = create_payment(test_client, shop_id, order.id).json()
    assert session["provider"] == "stripe"

    set_provider(shop_id, "mollie")
    intent = dual_shop["intents"]["pi_test1"]
    succeed(intent)

    if via == "webhook":
        response = signed_stripe_webhook(test_client, shop_id, stripe_succeeded_event(intent))
        assert response.status_code == 200, response.text
    else:
        body = test_client.get(f"/shops/{shop_id}/payments/{session['payment_id']}").json()
        assert (body["provider"], body["status"]) == ("stripe", "paid")

    assert db.session.get(PaymentTable, session["payment_id"]).status == "paid"
    assert get_order(order.id).status == "complete"
    # Mollie was never asked about a Stripe payment.
    assert dual_shop["mollie"].payments.created_payloads == []


@pytest.mark.parametrize("via", ["webhook", "poll"])
def test_mollie_payment_started_before_switching_to_stripe_completes_through_mollie(test_client, dual_shop, via):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "mollie")
    order = new_order(dual_shop)
    session = create_payment(test_client, shop_id, order.id).json()
    assert session["provider"] == "mollie"

    set_provider(shop_id, "stripe")
    dual_shop["mollie"].payments.set_status("tr_test1", "paid")

    if via == "webhook":
        assert mollie_webhook(test_client, shop_id).status_code == 200
    else:
        body = test_client.get(f"/shops/{shop_id}/payments/{session['payment_id']}").json()
        assert (body["provider"], body["status"]) == ("mollie", "paid")

    assert get_order(order.id).status == "complete"
    # Stripe was never asked about a Mollie payment.
    assert dual_shop["created"] == []


def test_mollie_payment_cannot_be_verified_once_its_key_is_removed(test_client, dual_shop):
    """Switching away must keep the old provider's credentials until its open payments are final."""
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "mollie")
    order = new_order(dual_shop)
    session = create_payment(test_client, shop_id, order.id).json()

    shop = db.session.get(ShopTable, shop_id)
    shop.payment_provider = "stripe"
    shop.payment_config = {"stripe": {"webhook_secret": WEBHOOK_SECRET}}
    db.session.commit()
    dual_shop["mollie"].payments.set_status("tr_test1", "paid")

    assert mollie_webhook(test_client, shop_id).status_code == 400
    # The poll answers with the stored status instead of failing, and retries on the next call.
    body = test_client.get(f"/shops/{shop_id}/payments/{session['payment_id']}").json()
    assert (body["status"], body["order_status"]) == ("pending", "pending")
    assert get_order(order.id).status == "pending"


def test_webhook_for_a_payment_of_another_shop_is_not_found(test_client, dual_shop, mollie_order):
    """Payments are looked up per shop: a webhook on one shop's URL can't touch another shop's payment."""
    create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    dual_shop["mollie"].payments.set_status("tr_test1", "paid")

    assert mollie_webhook(test_client, dual_shop["shop_id"]).status_code == 404
    assert get_order(mollie_order["order_id"]).status == "pending"


# --- Subscriptions ----------------------------------------------------------------------------------------


def recurring_order(shop) -> OrderTable:
    order = OrderTable(
        shop_id=shop["shop_id"],
        account_id=shop["account_id"],
        customer_order_id=1,
        order_info=[{"product_id": "product-1", "quantity": 1, "plan": "monthly"}],
        total=12.34,
    )
    db.session.add(order)
    db.session.commit()
    return order


def test_subscription_uses_stripe_on_a_mollie_shop(test_client, dual_shop, monkeypatch):
    set_provider(dual_shop["shop_id"], "mollie")
    order = recurring_order(dual_shop)

    subscriptions = []
    monkeypatch.setattr(
        stripe.Price,
        "list",
        lambda **_: SimpleNamespace(data=[SimpleNamespace(lookup_key="monthly-product-1", id="price_1")]),
    )

    def create_subscription(**kwargs):
        subscriptions.append(kwargs)
        return SimpleNamespace(
            id="sub_1",
            latest_invoice=SimpleNamespace(payment_intent=SimpleNamespace(id="pi_sub_1", client_secret="sub_secret")),
        )

    monkeypatch.setattr(stripe.Subscription, "create", create_subscription)

    response = test_client.post(f"/shops/{dual_shop['shop_id']}/stripe/subscription?order_id={order.id}")
    assert response.status_code == 201, response.text
    assert response.json() == {"clientSecret": "sub_secret", "subscriptionId": "sub_1"}

    (kwargs,) = subscriptions
    assert kwargs["api_key"] == "sk_test_dummy"
    assert kwargs["items"] == [{"price": "price_1", "quantity": 1}]
    assert get_order(order.id).stripe_payment_intent_id == "pi_sub_1"
    # The payments API was not involved: no Mollie call, no payment row.
    assert dual_shop["mollie"].payments.created_payloads == []
    assert db.session.query(PaymentTable).filter(PaymentTable.order_id == order.id).count() == 0


@pytest.mark.parametrize("provider", ["stripe", "mollie"])
def test_payments_api_refuses_recurring_orders(test_client, dual_shop, provider):
    """Whatever the shop's provider, a recurring order goes to the Stripe subscription route."""
    set_provider(dual_shop["shop_id"], provider)
    order = recurring_order(dual_shop)

    response = create_payment(test_client, dual_shop["shop_id"], order.id)
    assert response.status_code == 422
    assert "subscription" in response.text
    assert dual_shop["created"] == []
    assert dual_shop["mollie"].payments.created_payloads == []


# --- One open payment per order ---------------------------------------------------------------------------


def test_repeated_mollie_checkout_resumes_the_open_payment(test_client, fake_mollie, mollie_order):
    first = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()
    second = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])

    assert second.status_code == 201, second.text
    assert second.json()["payment_id"] == first["payment_id"]
    assert second.json()["redirect_url"] == CHECKOUT_URL
    assert len(fake_mollie.payments.created_payloads) == 1


def test_mollie_checkout_is_refused_while_a_payment_is_processing(test_client, fake_mollie, mollie_order):
    """A payment past its checkout (bank processing) can't be resumed or canceled: no second payment."""
    create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    fake_mollie.payments.set_status("tr_test1", "pending")

    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert response.status_code == 409
    assert "PAYMENT_IN_PROGRESS" in response.text
    assert len(fake_mollie.payments.created_payloads) == 1


def test_checkout_after_a_missed_webhook_completes_the_paid_order(test_client, fake_mollie, mollie_order):
    session = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()
    fake_mollie.payments.set_status("tr_test1", "paid")

    response = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert response.status_code == 409
    assert "ORDER_NOT_PAYABLE" in response.text
    assert db.session.get(PaymentTable, session["payment_id"]).status == "paid"
    assert get_order(mollie_order["order_id"]).status == "complete"
    assert len(fake_mollie.payments.created_payloads) == 1


def test_checkout_after_an_expired_mollie_payment_starts_a_new_one(test_client, fake_mollie, mollie_order):
    first = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"]).json()
    fake_mollie.payments.set_status("tr_test1", "expired")

    second = create_payment(test_client, mollie_order["shop_id"], mollie_order["order_id"])
    assert second.status_code == 201, second.text
    assert second.json()["payment_id"] != first["payment_id"]
    assert db.session.get(PaymentTable, first["payment_id"]).status == "expired"
    assert len(fake_mollie.payments.created_payloads) == 2


def test_switch_to_mollie_cancels_the_orders_open_stripe_intent(test_client, dual_shop):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "stripe")
    order = new_order(dual_shop)
    stripe_session = create_payment(test_client, shop_id, order.id).json()

    set_provider(shop_id, "mollie")
    response = create_payment(test_client, shop_id, order.id)

    assert response.status_code == 201, response.text
    assert response.json()["provider"] == "mollie"
    assert dual_shop["canceled"] == ["pi_test1"]
    assert db.session.get(PaymentTable, stripe_session["payment_id"]).status == "canceled"


def test_switch_to_stripe_cancels_the_orders_open_mollie_payment(test_client, dual_shop):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "mollie")
    order = new_order(dual_shop)
    mollie_session = create_payment(test_client, shop_id, order.id).json()
    dual_shop["mollie"].payments.set_cancelable("tr_test1")

    set_provider(shop_id, "stripe")
    response = create_payment(test_client, shop_id, order.id)

    assert response.status_code == 201, response.text
    assert response.json()["provider"] == "stripe"
    assert dual_shop["mollie"].payments.store["tr_test1"]["status"] == "canceled"
    assert db.session.get(PaymentTable, mollie_session["payment_id"]).status == "canceled"


def test_switch_is_refused_for_an_order_whose_old_payment_cannot_be_canceled(test_client, dual_shop):
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "mollie")
    order = new_order(dual_shop)
    create_payment(test_client, shop_id, order.id)  # open and, like most Mollie methods, not cancelable

    set_provider(shop_id, "stripe")
    response = create_payment(test_client, shop_id, order.id)

    assert response.status_code == 409
    assert "PAYMENT_IN_PROGRESS" in response.text
    assert dual_shop["created"] == []


# --- Webhooks and the older Stripe route ------------------------------------------------------------------


def test_webhook_from_another_provider_cannot_report_on_a_payment(test_client, dual_shop):
    """A verified Stripe event naming a Mollie payment's id is not applied to that payment."""
    shop_id = dual_shop["shop_id"]
    set_provider(shop_id, "mollie")
    order = new_order(dual_shop)
    create_payment(test_client, shop_id, order.id)

    intent = {"id": "tr_test1", "object": "payment_intent", "status": "succeeded", "amount": 200, "currency": "eur"}
    response = signed_stripe_webhook(test_client, shop_id, stripe_succeeded_event(intent))

    assert response.status_code == 404
    assert get_order(order.id).status == "pending"


def test_legacy_stripe_route_refuses_one_off_payments_on_a_mollie_shop(test_client, dual_shop):
    set_provider(dual_shop["shop_id"], "mollie")
    order = new_order(dual_shop)

    response = test_client.post(f"/shops/{dual_shop['shop_id']}/stripe/?order_id={order.id}")

    assert response.status_code == 409
    assert "PAYMENT_PROVIDER_MISMATCH" in response.text
    assert dual_shop["created"] == []


# --- Completing an order through PATCH /orders/{id} -------------------------------------------------------


def test_anonymous_patch_cannot_complete_an_unpaid_order(as_anonymous, fake_mollie, mollie_order):
    create_payment(as_anonymous, mollie_order["shop_id"], mollie_order["order_id"])

    response = as_anonymous.patch(f"/orders/{mollie_order['order_id']}", json={"status": "complete"})

    assert response.status_code == 401
    assert "ORDER_PAYMENT_REQUIRED" in response.text
    assert get_order(mollie_order["order_id"]).status == "pending"


def test_anonymous_patch_can_still_cancel_an_order(as_anonymous, fake_mollie, mollie_order):
    response = as_anonymous.patch(f"/orders/{mollie_order['order_id']}", json={"status": "cancelled"})
    assert response.status_code == 201, response.text
    assert get_order(mollie_order["order_id"]).status == "cancelled"


def test_anonymous_patch_completes_an_order_with_a_verified_stripe_payment(as_anonymous, stripe_order):
    """The older storefront flow (and subscriptions) still completes through the PATCH after Stripe's redirect."""
    create_payment(as_anonymous, stripe_order["shop_id"], stripe_order["order_id"])
    succeed(stripe_order["intents"]["pi_test1"])

    response = as_anonymous.patch(f"/orders/{stripe_order['order_id']}", json={"status": "complete"})
    assert response.status_code == 201, response.text
    assert get_order(stripe_order["order_id"]).status == "complete"


def test_shop_staff_can_complete_an_order_by_hand(as_cognito_user, fake_mollie, mollie_order):
    staff = as_cognito_user([str(mollie_order["shop_id"])])

    response = staff.patch(f"/orders/{mollie_order['order_id']}", json={"status": "complete"})
    assert response.status_code == 201, response.text
    assert get_order(mollie_order["order_id"]).status == "complete"


def test_staff_of_another_shop_cannot_complete_the_order(as_cognito_user, fake_mollie, mollie_order):
    other_shop = make_shop(with_config=False, random_shop_name=True)
    outsider = as_cognito_user([str(other_shop)])

    response = outsider.patch(f"/orders/{mollie_order['order_id']}", json={"status": "complete"})
    assert response.status_code == 403
    assert get_order(mollie_order["order_id"]).status == "pending"
