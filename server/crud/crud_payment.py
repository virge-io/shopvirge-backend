from decimal import Decimal
from uuid import UUID

from server.crud.base import CRUDBase
from server.db import db
from server.db.models import PaymentTable
from server.schemas.payment import PaymentCreate


class CRUDPayment(CRUDBase[PaymentTable, PaymentCreate, PaymentCreate]):
    def create_attempt(
        self, *, shop_id: UUID, order_id: UUID, provider: str, amount: Decimal, currency: str = "EUR"
    ) -> PaymentTable:
        """Persist a new payment attempt; the amount is the order's, never client input."""
        payment = PaymentTable(
            shop_id=shop_id,
            order_id=order_id,
            provider=provider,
            amount=amount,
            currency=currency,
            status="created",
        )
        db.session.add(payment)
        db.session.commit()
        return payment

    def open_attempts(self, *, order_id: UUID) -> list[PaymentTable]:
        """The order's attempts that exist at a provider and are not final yet, oldest first."""
        return (
            db.session.query(PaymentTable)
            .filter(
                PaymentTable.order_id == order_id,
                PaymentTable.provider_payment_id.isnot(None),
                PaymentTable.status.in_(("created", "pending")),
            )
            .order_by(PaymentTable.created_at)
            .all()
        )

    def get_by_provider_payment_id(self, *, shop_id: UUID, provider_payment_id: str) -> PaymentTable | None:
        return (
            db.session.query(PaymentTable)
            .filter(PaymentTable.shop_id == shop_id, PaymentTable.provider_payment_id == provider_payment_id)
            .first()
        )

    def get_for_shop(self, *, shop_id: UUID, payment_id: UUID) -> PaymentTable | None:
        return (
            db.session.query(PaymentTable)
            .filter(PaymentTable.shop_id == shop_id, PaymentTable.id == payment_id)
            .first()
        )


payment_crud = CRUDPayment(PaymentTable)
