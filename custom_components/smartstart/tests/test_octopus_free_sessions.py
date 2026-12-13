"""Octoplus free-electricity sessions (Happy Hours) are overlaid at 0p."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.smartstart.providers.base import RatePeriod
from custom_components.smartstart.providers.octopus_entity import (
    OctopusEntityProvider,
    apply_free_sessions,
)

T0 = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)


def _slots(n=8, price=0.291035):
    return [
        RatePeriod(T0 + timedelta(minutes=30 * i), T0 + timedelta(minutes=30 * (i + 1)), price)
        for i in range(n)
    ]


def test_whole_slots_inside_session_are_free():
    out = apply_free_sessions(_slots(), [(T0 + timedelta(hours=1), T0 + timedelta(hours=3))])
    assert [r.rate_cost_per_kwh for r in out] == [0.291035] * 2 + [0.0] * 4 + [0.291035] * 2


def test_partial_overlap_is_prorated():
    out = apply_free_sessions(_slots(1, 0.30), [(T0 + timedelta(minutes=15), T0 + timedelta(hours=1))])
    assert out[0].rate_cost_per_kwh == pytest.approx(0.15)


def test_no_sessions_returns_input():
    rates = _slots()
    assert apply_free_sessions(rates, []) is rates


@pytest.mark.asyncio
async def test_provider_reads_session_entity():
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    slots = [
        {"start": (now + timedelta(minutes=30 * i)).isoformat(),
         "end": (now + timedelta(minutes=30 * (i + 1))).isoformat(),
         "value_inc_vat": 0.29}
        for i in range(8)
    ]
    sess_eid = "event.octopus_energy_a_1234_octoplus_power_up_events"
    events = [
        {"start": now - timedelta(days=400), "end": now - timedelta(days=400, hours=-1)},  # old
        {"start": now + timedelta(hours=1), "end": now + timedelta(hours=2), "code": None},
        {"start": now + timedelta(hours=3), "end": now + timedelta(hours=4), "code": "25"},  # public session
    ]

    def get(eid):
        st = MagicMock()
        if eid == "event.cur":
            st.attributes = {"rates": slots}
        elif eid == sess_eid:
            st.attributes = {"events": events}
        else:
            st.attributes = {"rates": []}
        return st

    hass = MagicMock()
    hass.states.get = MagicMock(side_effect=get)
    hass.states.async_entity_ids = MagicMock(return_value=["event.cur", sess_eid])
    store = MagicMock(async_save=AsyncMock(), async_load=AsyncMock(return_value={}))
    with patch("custom_components.smartstart.providers.octopus_entity.Store", return_value=store):
        p = OctopusEntityProvider(hass, "event.cur", "event.next")
        assert p.free_session_entities() == [sess_eid]
        rates = await p.async_get_rates()
    assert [r.rate_cost_per_kwh for r in rates] == [0.29, 0.29, 0.0, 0.0, 0.29, 0.29, 0.29, 0.29]
    # Cache keeps the tariff price, not the free one.
    saved = store.async_save.await_args.args[0]["rates"]
    assert all(r["rate"] == 0.29 for r in saved)
