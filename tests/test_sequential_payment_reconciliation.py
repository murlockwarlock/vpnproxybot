from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from bot.models import PaymentStatus
from bot.services.yookassa_reconciliation import filter_real_competing_payments


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "offset", "ignored"),
    [
        (PaymentStatus.COMPLETED, -1, True),
        (PaymentStatus.COMPLETED, 0, False),
        (PaymentStatus.COMPLETED, 1, False),
        (PaymentStatus.COMPLETED, None, False),
    ],
)
async def test_competitor_requires_proof_of_completion_before_purchase(status, offset, ignored):
    created = datetime(2026, 11, 27, 14, 26, 15)
    candidate = SimpleNamespace(
        id=332,
        status=status,
        fulfillment_completed_at=created + timedelta(seconds=offset) if offset is not None else None,
    )
    found = await filter_real_competing_payments([candidate], payment_created_at=created)
    assert (not found) is ignored


@pytest.mark.asyncio
async def test_missing_purchase_time_preserves_completed_competitor():
    candidate = SimpleNamespace(id=332, status=PaymentStatus.COMPLETED, fulfillment_completed_at=datetime(2026, 1, 1))
    assert await filter_real_competing_payments([candidate], payment_created_at=None) == [candidate]
