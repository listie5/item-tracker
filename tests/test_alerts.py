"""Alert policy boundaries without a database, network or real clock."""

from decimal import Decimal

import pytest

from app.database import AlertState
from app.ebay import Listing
from app.notifier import AlertType
from app.tracker import REMINDER_INTERVAL, determine_alert


@pytest.mark.parametrize("price,fixed,elapsed,expected", [
    ("95.01", True, REMINDER_INTERVAL - 1, None),
    ("95.00", True, REMINDER_INTERVAL - 1, AlertType.PRICE_DROP),
    ("95.00", True, REMINDER_INTERVAL, AlertType.PRICE_DROP),
    ("96.00", True, REMINDER_INTERVAL, AlertType.STILL_AVAILABLE),
    ("50.00", False, REMINDER_INTERVAL - 1, None),
    ("50.00", False, REMINDER_INTERVAL, AlertType.STILL_AVAILABLE),
])
def test_alert_priority(price, fixed, elapsed, expected):
    listing = Listing("1", Decimal(price), "EUR", "EBAY_DE", fixed)
    state = AlertState(100, Decimal("100"))
    assert determine_alert(listing, state, Decimal("5"), 100 + elapsed) is expected


def test_unnotified_listing_is_new_even_after_two_weeks():
    listing = Listing("1", Decimal("80"), "EUR", "EBAY_DE", True)
    state = AlertState(None, None)
    assert determine_alert(listing, state, Decimal("5"), REMINDER_INTERVAL) is AlertType.NEW_LISTING
