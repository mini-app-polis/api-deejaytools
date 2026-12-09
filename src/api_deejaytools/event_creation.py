"""A new event's row, the same whether an admin creates it or someone buys it."""

from __future__ import annotations

import uuid

from .clock import now_ms
from .domain import season_year_from_date_string
from .models import Event


def new_event(
    *,
    name: str,
    start_date: str,
    end_date: str,
    timezone: str,
    created_by: str,
    season_year: str | None = None,
    series: str | None = None,
) -> Event:
    """An event to add. Its initial dates are the ones given; its season is
    derived from the first day unless one is named."""
    now = now_ms()
    return Event(
        id=str(uuid.uuid4()),
        name=name,
        start_date=start_date,
        end_date=end_date,
        initial_start_date=start_date,
        initial_end_date=end_date,
        timezone=timezone,
        season_year=season_year or season_year_from_date_string(start_date),
        series=series or None,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
