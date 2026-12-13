from datetime import datetime, timezone
from typing import List, Optional, Tuple
import logging
import re

from homeassistant.helpers.storage import Store

from .base import RateProvider, RatePeriod

_LOGGER = logging.getLogger(__name__)

_CACHE_VERSION = 1

# The Octopus integration reports booked Octoplus free-electricity sessions
# ("Happy Hours", Power-ups) on the power up events entity and never folds them
# into the tariff's `rates` attribute, so they're overlaid here at 0p.
FREE_SESSION_SUFFIX = "_octoplus_power_up_events"


def _to_dt(raw) -> datetime:
    dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def apply_free_sessions(
    rates: List[RatePeriod], sessions: List[Tuple[datetime, datetime]]
) -> List[RatePeriod]:
    """Return rates with each slot's price cut by the share of it inside a
    free session (a slot wholly inside one costs 0)."""
    if not sessions:
        return rates
    out = []
    for r in rates:
        slot = (r.end - r.start).total_seconds()
        free = sum(
            max(0.0, (min(r.end, e) - max(r.start, s)).total_seconds())
            for s, e in sessions
        )
        if free <= 0 or slot <= 0:
            out.append(r)
            continue
        paid = max(0.0, 1.0 - free / slot)
        out.append(RatePeriod(
            start=r.start, end=r.end, rate_cost_per_kwh=r.rate_cost_per_kwh * paid,
            rate_low=None if r.rate_low is None else r.rate_low * paid,
            rate_high=None if r.rate_high is None else r.rate_high * paid,
        ))
    return out


class OctopusEntityProvider(RateProvider):
    """Read rates from the Octopus Energy HA integration event entities."""

    def __init__(self, hass, current_day_entity: str, next_day_entity: str):
        self._hass = hass
        self._current_day_entity = current_day_entity
        self._next_day_entity = next_day_entity
        # Last good slots, persisted. After an HA restart the Octopus event
        # entities come back WITHOUT their `rates` attribute until Octopus next
        # fires them (up to ~30 min) — published Agile prices don't change, so
        # the cached future slots stand in until then.
        slug = re.sub(r"[^a-z0-9]+", "_", current_day_entity.lower()).strip("_")
        self._cache = Store(hass, _CACHE_VERSION, f"smartstart_rates_cache_{slug}")
        self._cached: Optional[List[RatePeriod]] = None
        self._saved_sig: Optional[tuple] = None
        self._sessions: List[Tuple[datetime, datetime]] = []

    def free_session_entities(self) -> List[str]:
        """Octoplus free-electricity session entities, one per account."""
        return sorted(
            eid for eid in self._hass.states.async_entity_ids("event")
            if eid.startswith("event.octopus_energy_") and eid.endswith(FREE_SESSION_SUFFIX)
        )

    def _free_sessions(self) -> List[Tuple[datetime, datetime]]:
        sessions: List[Tuple[datetime, datetime]] = []
        found = False
        for eid in self.free_session_entities():
            state = self._hass.states.get(eid)
            events = (state.attributes or {}).get("events") if state else None
            if events is None:
                continue
            found = True
            for ev in events:
                # Public free electricity sessions carry a code and are only
                # free above your baseline; joined Happy Hours have none.
                # (Joined Power Ups also have none: the integration doesn't
                # expose the event type yet, see BottlecapDave #1887.)
                if ev.get("code"):
                    continue
                try:
                    sessions.append((_to_dt(ev["start"]), _to_dt(ev["end"])))
                except (KeyError, ValueError, TypeError):
                    continue
        if found:
            now = datetime.now(timezone.utc)
            self._sessions = [(s, e) for s, e in sessions if e > now]
        # else: entity not populated yet (just restarted) — keep the last list.
        return self._sessions

    @property
    def name(self) -> str:
        return "Octopus Energy"

    async def async_get_rates(self) -> List[RatePeriod]:
        rates = await self._async_get_tariff_rates()
        sessions = self._free_sessions()
        if rates and sessions:
            first, last = rates[0].start, rates[-1].end
            hit = [(s, e) for s, e in sessions if e > first and s < last]
            if hit:
                _LOGGER.info(
                    "SmartStart: %d Octoplus free session(s) applied: %s",
                    len(hit), ", ".join(f"{s:%a %H:%M}-{e:%H:%M}" for s, e in hit),
                )
                rates = apply_free_sessions(rates, hit)
        return rates

    async def _async_get_tariff_rates(self) -> List[RatePeriod]:
        rates: List[RatePeriod] = []
        seen_starts: set = set()

        for entity_id in [self._current_day_entity, self._next_day_entity]:
            state = self._hass.states.get(entity_id)
            if state is None:
                _LOGGER.warning("SmartStart: entity %s not found", entity_id)
                continue

            raw = (state.attributes or {}).get("rates") or []
            _LOGGER.debug("SmartStart: %s → %d raw slots", entity_id, len(raw))

            for r in raw:
                try:
                    start_raw = r["start"]
                    end_raw = r["end"]
                    start_dt = (
                        start_raw
                        if isinstance(start_raw, datetime)
                        else datetime.fromisoformat(str(start_raw))
                    )
                    end_dt = (
                        end_raw
                        if isinstance(end_raw, datetime)
                        else datetime.fromisoformat(str(end_raw))
                    )
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=timezone.utc)
                    if end_dt.tzinfo is None:
                        end_dt = end_dt.replace(tzinfo=timezone.utc)

                    val = float(r["value_inc_vat"])

                    if start_dt not in seen_starts:
                        seen_starts.add(start_dt)
                        rates.append(
                            RatePeriod(start=start_dt, end=end_dt, rate_cost_per_kwh=val)
                        )
                except (KeyError, ValueError, TypeError) as exc:
                    _LOGGER.warning("SmartStart: skipping bad rate slot %s: %s", r, exc)

        rates.sort(key=lambda x: x.start)
        if rates:
            await self._save_cache(rates)
        else:
            rates = await self._load_cache()
            if rates:
                _LOGGER.info(
                    "SmartStart: OctopusEntityProvider — entities have no rates yet "
                    "(just restarted?); using %d cached slots until %s",
                    len(rates), rates[-1].end.strftime("%a %H:%M"),
                )
                return rates
        if rates:
            _LOGGER.info(
                "SmartStart: OctopusEntityProvider — %d slots loaded "
                "(%.5f – %.5f, cheapest %.5f @ %s)",
                len(rates),
                rates[0].rate_cost_per_kwh,
                rates[-1].rate_cost_per_kwh,
                min(r.rate_cost_per_kwh for r in rates),
                min(rates, key=lambda r: r.rate_cost_per_kwh).start.strftime("%H:%M"),
            )
        else:
            _LOGGER.warning(
                "SmartStart: OctopusEntityProvider — no slots from %s or %s "
                "(entities may not be loaded yet)",
                self._current_day_entity, self._next_day_entity,
            )
        return rates

    async def _save_cache(self, rates: List[RatePeriod]) -> None:
        sig = (len(rates), rates[0].start, rates[-1].end)
        self._cached = rates
        if sig == self._saved_sig:
            return
        self._saved_sig = sig
        await self._cache.async_save({"rates": [
            {"start": r.start.isoformat(), "end": r.end.isoformat(), "rate": r.rate_cost_per_kwh}
            for r in rates
        ]})

    async def _load_cache(self) -> List[RatePeriod]:
        if self._cached is None:
            raw = await self._cache.async_load() or {}
            cached = []
            for r in raw.get("rates") or []:
                try:
                    cached.append(RatePeriod(
                        start=datetime.fromisoformat(r["start"]),
                        end=datetime.fromisoformat(r["end"]),
                        rate_cost_per_kwh=float(r["rate"]),
                    ))
                except (KeyError, TypeError, ValueError):
                    continue
            self._cached = cached
        now = datetime.now(timezone.utc)
        return [r for r in self._cached if r.end > now]
