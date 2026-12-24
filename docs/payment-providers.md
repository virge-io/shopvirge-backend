---
title: Payment providers (Stripe and Mollie)
description: How a shop is configured for Stripe or Mollie, where credentials live, how to switch providers safely, what happens to payments in flight, and the current limitations.
---

# Payment providers (Stripe and Mollie)

This page explains how ShopVirge chooses between Stripe and Mollie for a shop, and how to configure and switch providers. For the exact request and response shapes of the payment endpoints, see [Payments](api/payments.md). For the Stripe-specific routes and subscriptions, see [Stripe](api/stripe.md).

## At a glance

- Each shop has **one** provider for new one-off payments: `shops.payment_provider`, either `stripe` (the default) or `mollie`.
- Customers **cannot choose** between Stripe and Mollie at checkout. The storefront shows only the shop's configured provider.
- Credentials for both providers can be stored at the same time. Only the configured provider is used for **new** payments.
- Every payment row records the provider it was created with. Webhooks and status polling use that provider, not the shop's current setting. Switching providers therefore only affects payments started after the switch.
- **Subscriptions always use Stripe**, whatever `payment_provider` is set to.
- There is no API or admin screen for these settings. They are changed directly in the database.

## Architecture

```mermaid
flowchart LR
    FE[Storefront] -->|"POST /shops/{id}/payments/"| API[Payments API]
    API -->|"get_provider(shop)"| REG[Provider registry]
    REG --> STRIPE[StripeProvider]
    REG --> MOLLIE[MollieProvider]
    STRIPE --> PSP1[(Stripe)]
    MOLLIE --> PSP2[(Mollie)]
    PSP1 -->|"webhook /webhooks/payments/stripe/{shop_id}"| WH[Webhook route]
    PSP2 -->|"webhook /webhooks/payments/mollie/{shop_id}"| WH
    WH --> PROC["apply_payment_event()"]
    POLL["GET /shops/{id}/payments/{payment_id}"] --> PROC
    PROC --> DONE["complete_order()"]
```

| Part | Where | What it does |
|------|-------|--------------|
| Provider interface | `server/payments/base.py` | `PaymentProvider`: `create_payment`, `handle_webhook`, `get_status`, and an optional completion check. |
| Registry | `server/payments/registry.py` | `PROVIDERS` maps `stripe` and `mollie` to one stateless instance each. `get_provider(shop)` returns the shop's provider; `get_provider(shop, "mollie")` returns a named one. |
| Stripe | `server/payments/stripe.py` | PaymentIntents (in-page confirmation), signed webhooks. Reuses the intent code of the older `/stripe/` route. |
| Mollie | `server/payments/mollie.py` | Hosted checkout (redirect). Webhooks are verified by fetching the payment back from Mollie. |
| Processing | `server/payments/processing.py` | `apply_payment_event()` stores the new status and completes the order when it is `paid`. Webhooks and polling both end up here. |
| Payment rows | `payments` table (`PaymentTable`) | One row per attempt: `provider`, `provider_payment_id`, `amount`, `status`. |

Providers hold no per-shop state. The endpoint copies the shop's settings into a plain `ShopPaymentSettings` object and passes it to every provider call.

### How the provider is chosen

| Call | Provider used |
|------|---------------|
| `POST /shops/{shop_id}/payments/` (new payment) | `shops.payment_provider` |
| `GET /shops/{shop_id}/payments/{payment_id}` (status poll) | The `provider` stored on that payment row |
| `POST /webhooks/payments/{provider}/{shop_id}` | The `{provider}` in the URL |
| `POST /shops/{shop_id}/stripe/subscription` | Always Stripe |

An unknown `payment_provider` value makes `POST /payments/` answer `400`. An unknown provider in a webhook URL answers `404`.

## Configuration

### Where credentials are stored

| Setting | Column | Used for |
|---------|--------|----------|
| Provider for new payments | `shops.payment_provider` | `stripe` or `mollie`. Defaults to `stripe`. |
| Stripe secret key | `shops.stripe_secret_key` | All Stripe API calls: payments, polling, subscriptions. |
| Stripe publishable key | `shops.stripe_public_key` | Returned to the storefront for Stripe Elements. |
| Stripe webhook signing secret | `shops.payment_config` → `stripe.webhook_secret` | Verifying `POST /webhooks/payments/stripe/{shop_id}`. Optional (see below). |
| Mollie API key | `shops.payment_config` → `mollie.api_key` | All Mollie API calls: payments, polling, webhook verification. |

`payment_config` is a JSONB column keyed by provider id. Both providers' settings can sit in it together:

```json
{
  "mollie": {"api_key": "test_…"},
  "stripe": {"webhook_secret": "whsec_…"}
}
```

The secret values (`stripe_secret_key` and everything in `payment_config`) are not returned by any shop endpoint. `GET /shops/config/{shop_id}` returns `payment_provider`, so the storefront knows which checkout to show, and the publishable `stripe_public_key`.

### Configure a Stripe shop

Stripe is the default, so a shop with Stripe keys works without further changes:

```sql
UPDATE shops
SET payment_provider = 'stripe',
    stripe_secret_key = 'sk_test_…',
    stripe_public_key = 'pk_test_…'
WHERE id = '<shop_id>';
```

Webhooks are optional for Stripe: the return page's status poll also completes orders. To receive them, add an endpoint `https://<api>/webhooks/payments/stripe/<shop_id>` in the shop's Stripe dashboard for `payment_intent.succeeded`, `payment_intent.payment_failed` and `payment_intent.canceled`, and store its signing secret:

```sql
UPDATE shops
SET payment_config = jsonb_set(payment_config, '{stripe}', '{"webhook_secret": "whsec_…"}')
WHERE id = '<shop_id>';
```

Without a signing secret, Stripe webhooks for that shop are refused with `400`.

### Configure a Mollie shop

```sql
UPDATE shops
SET payment_provider = 'mollie',
    payment_config = jsonb_set(payment_config, '{mollie}', '{"api_key": "test_…"}')
WHERE id = '<shop_id>';
```

There is nothing to set up in the Mollie dashboard. The backend sends a `webhookUrl` with each payment, built from `PUBLIC_BASE_URL`: `<PUBLIC_BASE_URL>/webhooks/payments/mollie/<shop_id>`. When `PUBLIC_BASE_URL` contains `localhost` or `127.0.0.1`, no `webhookUrl` is sent, because Mollie refuses non-public URLs. Statuses then move only through polling. Use a `test_…` key for testing: Mollie's test checkout lets you choose paid, failed, canceled or expired.

## Switching providers

Switching only changes `payment_provider`. **Keep the old provider's credentials** in place:

```sql
-- Stripe → Mollie: add the Mollie key, keep the Stripe keys and webhook secret
UPDATE shops
SET payment_provider = 'mollie',
    payment_config = jsonb_set(payment_config, '{mollie}', '{"api_key": "live_…"}')
WHERE id = '<shop_id>';

-- Mollie → Stripe: keep payment_config.mollie.api_key
UPDATE shops
SET payment_provider = 'stripe'
WHERE id = '<shop_id>';
```

The change takes effect on the next `POST /payments/`. No deploy or restart is needed.

### Payments already in progress

A payment started before the switch is finished by **its original provider**:

- **Webhooks:** the webhook URL names the provider, so Stripe keeps calling `/webhooks/payments/stripe/…` and Mollie keeps calling `/webhooks/payments/mollie/…`. Both are verified with the shop's stored credentials for that provider.
- **Polling:** `GET /payments/{payment_id}` uses the provider saved on the payment row.

Both only work while the old provider's credentials are still stored. If they are removed too early, the webhook for that provider answers `400`, the poll keeps returning the last stored status, and the order stays `pending` even though the customer paid. Remove old credentials only after its open payments are final. Mollie payments expire on their own; Stripe PaymentIntents can stay open much longer.

An order that was **not yet paid** when the shop switched uses the new provider at its next checkout, because `POST /payments/` reads the shop's current setting. Before creating the new payment, the backend checks the order's open attempt at the old provider:

- If it turns out to be paid already, the order is completed and the checkout answers `409 ORDER_NOT_PAYABLE`.
- If the old provider can cancel it (a Stripe PaymentIntent that hasn't been confirmed, or a Mollie payment Mollie marks as cancelable), it is canceled and the new payment is created.
- Otherwise the checkout answers `409 PAYMENT_IN_PROGRESS` until the old payment is final. Most open Mollie payments can't be canceled, but they expire on their own.

This way an order never has two open payments that a customer could both pay.

## Webhooks and status updates

Orders are completed by the backend, never by the storefront, for one-off payments:

1. A webhook arrives at `POST /webhooks/payments/{provider}/{shop_id}`.
2. The provider verifies it:
    - **Stripe:** checks the `Stripe-Signature` header against `payment_config.stripe.webhook_secret`. Event types other than the three above are acknowledged and ignored.
    - **Mollie:** the body only contains `id=tr_…`. The backend fetches that payment from Mollie and trusts only the API's answer.
3. The payment is looked up by `(shop_id, provider_payment_id)` and must have been made with the provider named in the URL. An unknown payment answers `404`, so the provider retries later.
4. `apply_payment_event()` stores the status. A `paid` payment never changes status again.
5. On `paid`, `complete_order()` checks the payment against the order (Stripe: intent, customer, amount, delivery address; Mollie: `metadata.order_id` and amount), then deducts stock and sends the mails and Discord message.

`complete_order()` locks the order and does nothing for an order that is no longer `pending`, so webhook retries and a poll arriving at the same time are harmless.

**Polling** is the fallback when there is no webhook (local development, or a late or missed webhook). After the customer returns, the storefront calls `GET /shops/{shop_id}/payments/{payment_id}` every 2 seconds for up to 60 seconds. While the payment isn't final, each call fetches the status from the provider and runs the same `apply_payment_event()`. A payment that is `paid` but whose order is still `pending` is synced again too.

Payment statuses: `created → pending → paid | failed | canceled | expired`.

An order has at most one open payment:

- **Stripe** keeps one PaymentIntent per order, so a repeated checkout returns the same payment.
- **Mollie:** if the customer left Mollie's checkout and checks out again, the open payment is resumed: same `payment_id`, same checkout page. A payment the bank is still processing answers `409 PAYMENT_IN_PROGRESS`. A failed, canceled or expired payment doesn't block a retry: the next checkout creates a new one.

Shop staff can still complete an order by hand (the shop editor's "mark as complete"). `PATCH /orders/{order_id}` with `status: complete` accepts an order without a verified Stripe PaymentIntent only from a credential for the order's shop.

## Storefront checkout

The storefront (`shop-poc`) reads `payment_provider` from `GET /shops/config/{shop_id}`:

| | Stripe shop | Mollie shop |
|---|---|---|
| Payment UI | Stripe Payment Element in the page (`flow: client_confirmation`) | Redirect to Mollie's hosted checkout (`flow: redirect`) |
| Delivery address | Collected by Stripe's Address Element; the backend copies it from the verified PaymentIntent | Collected by the storefront's own form and sent as `shipping_address` with `POST /payments/` (required for shippable orders) |
| stripe.js | Loaded | Not loaded |
| Return page | `/complete/<order_id>?payment_id=…`, polls until final | Same |

## Subscriptions

Subscriptions are Stripe-only and don't use the payments API:

- Recurring orders (a `monthly` or `yearly` plan) are refused by `POST /payments/` with `422`, for both providers.
- The storefront sends them to `POST /shops/{shop_id}/stripe/subscription`, which always uses `shops.stripe_secret_key`, even when `payment_provider` is `mollie`. No `payments` row is created.
- Completion follows the older flow: after Stripe's redirect, the storefront PATCHes the order to `complete`, and the backend verifies the PaymentIntent first.

A Mollie shop that sells subscriptions therefore still needs its Stripe keys.

## Limitations

- **One provider per shop at a time.** Customers can't choose between Stripe and Mollie at checkout. Mollie's hosted checkout does let the customer choose a payment *method* (iDEAL, card, Bancontact and so on), depending on what's enabled in the shop's Mollie dashboard.
- **No API for provider settings.** `payment_provider`, `payment_config` and the Stripe keys are set in the database.
- **Subscriptions are Stripe-only.**
- **Switching back and forth on one order.** If the same unpaid order goes Stripe → Mollie → Stripe, its Stripe PaymentIntent was canceled at the first switch, and the Stripe checkout can't use it again. The customer has to place a new order.
- **No refunds** through the backend. If a customer still manages to pay twice, the order completes once and the backend logs "Paid payment for an order that is not pending; refund or reopen manually".
- **The older `/shops/{shop_id}/stripe/` one-off route** still exists for older storefronts. It answers `409 PAYMENT_PROVIDER_MISMATCH` for shops whose provider isn't Stripe.
- **EUR only:** payments are created in EUR.

## Troubleshooting

| Symptom | Cause |
|---------|-------|
| `400` on `POST /payments/` | The configured provider has no credentials (`stripe_secret_key`, or `payment_config.mollie.api_key`), or `payment_provider` has an unknown value. |
| `409 PAYMENT_IN_PROGRESS` on `POST /payments/` | An earlier payment for the order is still open and can't be resumed or canceled, or its provider's credentials are gone. Retry once it is final. |
| `409 PAYMENT_PROVIDER_MISMATCH` on `POST /shops/{shop_id}/stripe/` | The shop's provider isn't Stripe; use `POST /shops/{shop_id}/payments/`. |
| `401` / `403 ORDER_PAYMENT_REQUIRED` on `PATCH /orders/{order_id}` | Completing an order without a verified Stripe PaymentIntent needs a credential for the order's shop. |
| `400` on a Stripe webhook | Bad signature, or no `payment_config.stripe.webhook_secret`. |
| `400` on a Mollie webhook | No `id` in the body, or the shop has no Mollie API key (for example removed after switching to Stripe). |
| `404` on a webhook | Unknown provider in the URL, no payment with that id in this shop, or the payment was made with another provider. |
| A payment from before a switch never completes | The old provider's credentials were removed. Restore them; the next webhook or poll completes the order. |
| Mollie status never changes locally | `PUBLIC_BASE_URL` is localhost, so no webhook is sent. The return page's poll still updates it. |
