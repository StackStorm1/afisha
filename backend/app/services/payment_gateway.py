from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class PaymentResult:
    """Результат обращения к платёжному шлюзу."""

    succeeded: bool
    timed_out: bool = False
    reason: str | None = None


class PaymentGateway(Protocol):
    """Интерфейс платёжного шлюза для оплаты заказа (US-14, US-16)."""

    async def charge(
        self,
        *,
        order_id: UUID,
        amount: Decimal,
        method: str = "card",
    ) -> PaymentResult: ...


class DemoPaymentGateway:
    """Встроенная реализация шлюза без внешнего эквайринга.

    По умолчанию подтверждает платёж. При передаче `force_decline=True`
    имитирует отказ шлюза (402 PAYMENT_FAILED) для проверки сценария US-16.
    """

    def __init__(
        self, *, force_decline: bool = False, force_timeout: bool = False
    ) -> None:
        self.force_decline = force_decline
        self.force_timeout = force_timeout

    async def charge(
        self,
        *,
        order_id: UUID,
        amount: Decimal,
        method: str = "card",
    ) -> PaymentResult:
        if self.force_timeout:
            return PaymentResult(
                succeeded=False,
                timed_out=True,
                reason="Платёжный шлюз не ответил вовремя",
            )
        if self.force_decline:
            return PaymentResult(succeeded=False, reason="Платёж отклонён шлюзом")
        return PaymentResult(succeeded=True)


def get_payment_gateway() -> PaymentGateway:
    """Зависимость FastAPI для подмены шлюза в тестах и при интеграции."""
    return DemoPaymentGateway()
