"""The demo's business day (DD38, O3, O4; log D111): one zone and one function for every table
that is keyed by a day.

A day is the Buenos Aires calendar day of an instant, for the spend ledger, the daily counters
and the operator's view alike, so they can never disagree about which day a request belongs to.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

BUSINESS_ZONE = ZoneInfo("America/Argentina/Buenos_Aires")


def day_of(instant: datetime) -> date:
    return instant.astimezone(BUSINESS_ZONE).date()
