---
title: Payments (provider-agnostic)
description: Pluggable checkout payments for Mollie and Stripe: endpoints, flows, webhook verification, per-shop configuration and webhook-driven order completion.
---

# Payments (provider-agnostic)

One-off checkout payments go through a pluggable provider layer. Each shop selects a payment service provider (PSP) in `ShopTable.payment_provider`, and the storefront talks only to provider-agnostic endpoints. **Mollie** and **Stripe** are implemented; another PSP is one class. To configure a shop or switch it between providers, see [Payment providers](../payment-providers.md).

## At a glance

- `POST /shops/{shop_id}/payments/` starts a payment for a pending order and answers with a `flow`: `redirect` (Mollie) or `client_confirmation` (Stripe Elements).
- The amount is always the order's `total`; the client never sends a price.
- Orders are completed by the **backend**: a verified webhook, or the poll in `GET /shops/{shop_id}/payments/{payment_id}`, runs the idempotent `complete_order()`. The storefront no longer PATCHes the order to `complete`.
- Mollie does not collect a delivery address, so shippable Mollie orders send `shipping_address` with the POST. Stripe keeps collecting it in the Address Element and the backend copies it from the verified PaymentIntent.
- Subscriptions stay on the [Stripe routes](stripe.md).

## The files

| File | Role |
|------|------|
| `server/payments/base.py` | `PaymentProvider` ABC, `ShopPaymentSettings` / `PaymentRequest` (plain inputs), `PaymentSession` / `PaymentEvent` / `PaymentStatus`. |
| `server/payments/registry.py` | `get_provider(shop)` resolves `shop.payment_provider`. |
| `server/payments/mollie.py` | Mollie: hosted checkout, redirect flow, fetch-back webhook verification. |
| `server/payments/stripe.py` | Stripe: PaymentIntents via `server/services/stripe_checkout.py`, signed webhooks. |
| `server/payments/processing.py` | `apply_payment_event()`: the one funnel from provider events to payment and order state. |
| `server/services/order_lifecycle.py` | `complete_order()`, `deduct_stock()`, `notify_order_complete()`, shared with the orders PATCH. |
| `server/services/stripe_checkout.py` | The Stripe intent/customer steps shared with the legacy `/stripe/` route. |
| `server/api/endpoints/payments/` | `checkout.py` (POST/GET) and `webhooks.py`. |
| `server/db/models.py` → `PaymentTable` | Payment attempts: provider, `provider_payment_id`, amount, status, trimmed raw payload. |

## Endpoints

| Route | Auth | Purpose |
|-------|------|---------|
| `POST /shops/{shop_id}/payments/` | none (storefront) | Body `{order_id, return_url, shipping_address?}`. Only `pending`, one-off orders with a positive total are payable (`409` / `422` otherwise). `{payment_id}` in `return_url` is replaced by the new payment's id. |
| `GET /shops/{shop_id}/payments/{payment_id}` | none (storefront) | Status poll for the return page. Syncs from the PSP while the payment is not final, so it is also the **webhook fallback** (local dev, late webhooks). |
| `POST /webhooks/payments/{provider}/{shop_id}` | none (PSPs call it) | Verifies the event per provider, stores the status and completes the order on `paid`. |

### Request

```json
{
  "order_id": "…",
  "return_url": "https://shop.example/nl/complete/<order_id>?payment_id={payment_id}",
  "shipping_address": {
    "name": "Alex Example",
    "phone": "+31612345678",
    "address": {"line1": "Example street 1", "line2": null, "postal_code": "1234 AB", "city": "Amsterdam", "country": "NL"}
  }
}
```

`shipping_address` has the same shape as the snapshot the Stripe flow stores on `orders.shipping_address`. It is required (`422 SHIPPING_ADDRESS_REQUIRED`) when the order holds a shippable product and the provider does not collect addresses (Mollie), and ignored otherwise. `country` is ISO 3166-1 alpha-2.

### The `PaymentSession` response

```json
{
  "payment_id": "…",
  "order_id": "…",
  "provider": "mollie",
  "status": "pending",
  "amount": 12.5,
  "currency": "EUR",
  "flow": "redirect",
  "redirect_url": "https://www.mollie.com/checkout/…",
  "client_secret": null,
  "publishable_key": null
}
```

`flow` is the only thing the storefront branches on:

- **`redirect`** (Mollie): send the browser to `redirect_url`.
- **`client_confirmation`** (Stripe): confirm in-page with Stripe Elements using `client_secret` and `publishable_key`.

`GET /shops/config/{shop_id}` also returns `payment_provider`, so the storefront knows before the POST whether to show its own address form.

## Checkout flow

```mermaid
sequenceDiagram
    autonumber
    participant FE as Storefront
    participant API as Backend
    participant PSP as PSP (Mollie/Stripe)

    FE->>API: POST /orders/ (status=pending)
    FE->>API: POST /shops/{id}/payments/ {order_id, return_url, shipping_address?}
    API->>PSP: create payment (amount = order.total)
    PSP-->>API: payment id + checkout details
    API-->>FE: PaymentSession {flow, redirect_url | client_secret}
    FE->>PSP: customer pays (redirect or Elements)
    PSP->>API: POST /webhooks/payments/{provider}/{shop_id}
    API->>PSP: verify (fetch-back / signature)
    API->>API: payment → paid, complete_order() (stock, mails, Discord)
    PSP-->>FE: browser lands on return_url
    FE->>API: GET /shops/{id}/payments/{payment_id} (poll until final)
    API-->>FE: {status: "paid", order_status: "complete"}
```

## Payment status lifecycle

`created → pending → paid | failed | canceled | expired`

Provider statuses are mapped in each provider module (`MOLLIE_STATUS_MAP`, `STRIPE_INTENT_STATUS_MAP`). A payment never leaves `paid`. An order has at most one open payment. Before a new attempt, `POST /payments/` checks the order's open attempts at their own provider: a Mollie checkout the customer left (`open`) is resumed with the same `payment_id` and checkout URL; a final status found there is applied (a `paid` one completes the order and answers `409 ORDER_NOT_PAYABLE`); an attempt the provider can cancel is canceled; and one that can still be paid, such as a Mollie payment the bank is processing, answers `409 PAYMENT_IN_PROGRESS`. A failed, canceled or expired attempt does not block checkout: the next POST creates a new payment row. Stripe keeps one PaymentIntent per order (the legacy route's rule), so a repeated POST answers with the same payment.

## Verification before completion

Both webhook routes are unauthenticated by design; safety comes from the provider:

- **Mollie** sends only a payment id. The backend fetches that payment back with the shop's key and trusts only the API response. Before completing, it checks that the payment's `metadata.order_id` and amount match the order.
- **Stripe** events must carry a valid `Stripe-Signature` for `payment_config["stripe"]["webhook_secret"]`; without a secret the webhook is refused. Completion runs the same checks as the legacy completion PATCH (`verified_shipping_address`: intent id, customer, `succeeded`, EUR amount, delivery address for shippable orders) and stores the shipping snapshot.

A paid payment that fails these checks stays `paid` with its order `pending`, and an error is logged for manual follow-up.

`complete_order()` locks the order row and does nothing for an order that is no longer pending, so webhook retries, a poll racing a webhook, and a legacy PATCH are harmless: stock is deducted and mails are sent once.

## Per-shop configuration

| Column | Meaning |
|--------|---------|
| `shops.payment_provider` | `"stripe"` (default) or `"mollie"`. |
| `shops.payment_config` | JSONB, keyed by provider id. |

```json
{
  "mollie": {"api_key": "live_…"},
  "stripe": {"webhook_secret": "whsec_…"}
}
```

Stripe keeps reading `stripe_secret_key` / `stripe_public_key`, so existing shops need no data change. Switching a shop to Mollie is a data change, not a deploy:

```sql
UPDATE shops
SET payment_provider = 'mollie',
    payment_config = '{"mollie": {"api_key": "live_…"}}'
WHERE id = '…';
```

For Stripe webhooks, add an endpoint `https://<api>/webhooks/payments/stripe/<shop_id>` for `payment_intent.succeeded`, `payment_intent.payment_failed` and `payment_intent.canceled` in the shop's Stripe dashboard and store its signing secret. Without it, the return-page poll still completes orders.

## Local development with Mollie

Mollie refuses non-public webhook URLs, so when `PUBLIC_BASE_URL` points at `localhost` no `webhookUrl` is sent and statuses move through the poll instead. To test real webhooks, expose the dev server (for example with ngrok) and set `PUBLIC_BASE_URL`. Use a Mollie **test** key (`test_…`); Mollie's test checkout lets you pick paid, failed or expired.

## Adding a provider

1. Implement `PaymentProvider` in `server/payments/<name>.py`: `create_payment`, `handle_webhook`, `get_status`, and optionally `completion_shipping_address` (verification), `collects_shipping_address`, `resume_payment` and `cancel_payment` (used to keep one open payment per order).
2. Register an instance in `PROVIDERS` in `server/payments/registry.py`.
3. Document its `payment_config["<name>"]` keys here.
4. Fake the PSP client at its seam in `tests/unit_tests/api/test_payments.py` (the Mollie tests fake `MollieProvider._get_client` with real SDK objects).

## Troubleshooting

| Symptom | Cause |
|---------|-------|
| `400` on `POST /payments/` | The shop's provider has no credentials (`stripe_secret_key`, or `payment_config.mollie.api_key`). |
| `422 SHIPPING_ADDRESS_REQUIRED` | Shippable order on a Mollie shop without `shipping_address`. |
| `409 ORDER_NOT_PAYABLE` | The order is already complete or cancelled, or an earlier attempt turned out to be paid (the order is then completed). |
| `409 PAYMENT_IN_PROGRESS` | An earlier payment for the order is still open and can't be resumed or canceled (for example a Mollie payment the bank is processing), or its provider's credentials are missing. Retry once it is final. |
| Payment `paid`, order `pending` | Verification refused completion (amount, customer, or missing Stripe delivery address); see the error log for the order id. |
| Mollie status never moves locally | No webhook on localhost: poll `GET /payments/{payment_id}`. |
