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
"""Apply normalized payment events to our payment and order state.

The single funnel between providers and the order lifecycle: webhook delivery
and poll-time status sync both end up here, so completion semantics exist
exactly once.
"""

from uuid import UUID

import structlog

from server.db import db
from server.db.models import OrderTable, PaymentTable
from server.payments.base import PaymentEvent, PaymentProvider, PaymentStatus, PaymentVerificationFailed
from server.services.order_lifecycle import complete_order

logger = structlog.get_logger(__name__)


def apply_payment_event(*, payment_id: UUID, event: PaymentEvent, provider: PaymentProvider) -> PaymentTable:
    """Persist a payment status change and complete the order when it is paid.

    Idempotent: a replay (Mollie retries webhooks, polls race webhooks) finds the payment already in its
    status and :func:`complete_order` finds the order already complete. A payment never leaves ``paid``.
    """
    payment = db.session.get(PaymentTable, payment_id, with_for_update=True, populate_existing=True)
    old_status = payment.status
    if old_status == PaymentStatus.PAID.value and event.status != PaymentStatus.PAID:
        logger.warning(
            "Ignoring status change of a paid payment",
            payment_id=str(payment_id),
            provider=payment.provider,
            new_status=event.status.value,
        )
    else:
        payment.status = event.status.value
        if event.raw is not None:
            payment.raw = event.raw
    order_id = payment.order_id
    db.session.commit()

    if old_status != payment.status:
        logger.info(
            "Payment status changed",
            payment_id=str(payment_id),
            provider=payment.provider,
            provider_payment_id=payment.provider_payment_id,
            old_status=old_status,
            new_status=payment.status,
        )

    if payment.status == PaymentStatus.PAID.value and event.status == PaymentStatus.PAID:

        def verify(order: OrderTable) -> dict | None:
            return provider.completion_shipping_address(order=order, event=event)

        try:
            complete_order(order_id, verify=verify)
        except PaymentVerificationFailed as exc:
            logger.error(
                "Paid payment does not match its order; order left pending",
                payment_id=str(payment_id),
                order_id=str(order_id),
                provider=payment.provider,
                error=str(exc),
            )
    return payment
