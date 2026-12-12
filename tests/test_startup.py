"""Non-blocking setup, cached sensor values, reauth and retry cleanup."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, date, datetime, timedelta

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import eloverblik_dk
from custom_components.eloverblik_dk.api import (
    ElOverblikApiError,
    ElOverblikAuthError,
    ElOverblikRateLimitError,
    EnergyReading,
    MeteringPoint,
)
from custom_components.eloverblik_dk.const import (
    CONF_HISTORY_DAYS,
    CONF_IMPORT_STATISTICS,
    CONF_METERING_POINTS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL_HOURS,
    DOMAIN,
)
from custom_components.eloverblik_dk.coordinator import storage_key
from tests.fake_client import FakeElOverblikClient

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CONSUMPTION = MeteringPoint(
    metering_point_id="571313174000000017",
    type_of_mp="E17",
    direction="consumption",
    address="Nørregade 12, 8000 Aarhus C",
    meter_reading_occurrence="PT1H",
)
EXPORT = MeteringPoint(
    metering_point_id="571313174000000066",
    type_of_mp="D06",
    direction="export",
    address="Nørregade 12, 8000 Aarhus C",
    meter_reading_occurrence="PT1H",
)


class _Gate:
    """Holds the first metering-point request until the test releases it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()


def _reading(point: MeteringPoint, moment: datetime, kwh: float) -> EnergyReading:
    return EnergyReading(point.metering_point_id, moment, timedelta(hours=1), kwh)


def _entry(hass, *points: MeteringPoint) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ElOverblik (DK)",
        data={
            CONF_REFRESH_TOKEN: "token",
            CONF_METERING_POINTS: [point.as_dict() for point in points],
        },
        options={
            CONF_SCAN_INTERVAL_HOURS: 6,
            CONF_HISTORY_DAYS: 30,
            CONF_IMPORT_STATISTICS: False,
        },
        unique_id="account",
    )
    entry.add_to_hass(hass)
    return entry


def _entity_id(hass, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


def _reauth_flows(hass) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(eloverblik_dk, "ElOverblikClient", FakeElOverblikClient)
    monkeypatch.setattr(
        "custom_components.eloverblik_dk.coordinator.current_time",
        lambda tz: datetime(2026, 11, 26, 12, tzinfo=tz),
    )


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    held = _Gate()

    async def _points(self):
        held.started.set()
        await held.release.wait()
        if type(self).meter_error is not None:
            raise type(self).meter_error
        return list(type(self).points)

    monkeypatch.setattr(FakeElOverblikClient, "async_get_metering_points", _points)
    return held


def _cache(point: MeteringPoint, *, readings: list[dict], summary: dict | None) -> dict:
    payload: dict = {"point": point.as_dict(), "readings": readings}
    if summary is not None:
        payload["summary"] = summary
    return {
        "version": 1,
        "minor_version": 1,
        "data": {
            "covered_from": {},
            "year": 2026,
            "points": {point.metering_point_id: payload},
        },
    }


async def test_setup_returns_before_the_api_answers(hass, clock, gate) -> None:
    """Setup finishes while the first request is still waiting."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 3.0)
    ]
    entry = _entry(hass, CONSUMPTION)
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    started = time.perf_counter()
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert time.perf_counter() - started < 1
    assert gate.started.is_set()
    assert not gate.release.is_set()
    assert FakeElOverblikClient.calls == []
    await hass.async_block_till_done()
    entity_id = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    assert hass.states.get(entity_id).state == "unavailable"

    gate.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get(entity_id).state) == pytest.approx(3.0)
    assert entry.runtime_data.coordinator.last_fetch_window[0] == date(2026, 1, 1)


async def test_cached_values_are_shown_before_the_api_answers(
    hass, clock, gate, hass_storage
) -> None:
    """Selected sensors exist at once and show the stored year until refresh."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION, EXPORT]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 9.0)
    ]
    entry = _entry(hass, CONSUMPTION, EXPORT)
    hass_storage[storage_key(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "data": {
            "covered_from": {},
            "year": 2026,
            "points": {
                CONSUMPTION.metering_point_id: {
                    "point": CONSUMPTION.as_dict(),
                    "summary": {"day_total_kwh": 1.0},
                    "readings": [
                        {
                            "start": "2026-01-15T12:00:00+00:00",
                            "duration": 3600,
                            "kwh": 4.0,
                        },
                        {
                            "start": "2026-11-24T10:00:00+00:00",
                            "duration": 3600,
                            "kwh": 3.0,
                        },
                    ],
                },
                EXPORT.metering_point_id: {
                    "point": EXPORT.as_dict(),
                    "readings": [
                        {
                            "start": "2026-11-24T09:00:00+00:00",
                            "duration": 3600,
                            "kwh": 0.8,
                        }
                    ],
                },
            },
        },
    }
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    started = time.perf_counter()
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert time.perf_counter() - started < 1
    await hass.async_block_till_done()

    day = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    year = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_year_total")
    export = _entity_id(hass, f"{EXPORT.metering_point_id}_day_total")
    assert float(hass.states.get(day).state) == pytest.approx(3.0)
    assert float(hass.states.get(year).state) == pytest.approx(7.0)
    assert float(hass.states.get(export).state) == pytest.approx(0.8)
    assert FakeElOverblikClient.calls == []

    gate.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_fetch_window[0] == date(2026, 11, 12)
    assert float(hass.states.get(day).state) == pytest.approx(9.0)
    assert float(hass.states.get(year).state) == pytest.approx(13.0)
    assert float(hass.states.get(export).state) == pytest.approx(0.8)


async def test_summary_without_readings_is_shown_but_the_year_is_fetched(
    hass, clock, gate, hass_storage
) -> None:
    """A stored summary is visible immediately. Without readings the year is fetched."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 5.0)
    ]
    entry = _entry(hass, CONSUMPTION)
    hass_storage[storage_key(entry.entry_id)] = _cache(
        CONSUMPTION,
        readings=[],
        summary={
            "latest_data_date": "2026-11-20",
            "day_total_kwh": 2.5,
            "month_total_kwh": 2.5,
            "year_total_kwh": 2.5,
        },
    )
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    day = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    assert float(hass.states.get(day).state) == pytest.approx(2.5)

    gate.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.coordinator.last_fetch_window[0] == date(2026, 1, 1)
    assert float(hass.states.get(day).state) == pytest.approx(5.0)


async def test_background_auth_failure_starts_reauth_once(
    hass, clock, hass_storage
) -> None:
    """An invalid token during the background fetch opens one reauth flow."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.meter_error = ElOverblikAuthError("expired")
    entry = _entry(hass, CONSUMPTION)
    hass_storage[storage_key(entry.entry_id)] = _cache(
        CONSUMPTION,
        readings=[{"start": "2026-11-24T10:00:00+00:00", "duration": 3600, "kwh": 3.0}],
        summary=None,
    )
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    day = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    )
    assert float(day.state) == pytest.approx(3.0)
    assert len(_reauth_flows(hass)) == 1
    assert entry.runtime_data.coordinator._unsub_refresh is None

    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_reauth_flows(hass)) == 1
    assert float(hass.states.get(day.entity_id).state) == pytest.approx(3.0)


async def test_rate_limit_keeps_cached_values_and_unload_cancels_the_retry(
    hass, clock
) -> None:
    """Retry-After is scheduled, the saved value stays, and unload drops the timer."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 3.0)
    ]
    entry = _entry(hass, CONSUMPTION)
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinator
    entity_id = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")

    FakeElOverblikClient.series_error = ElOverblikRateLimitError("busy", retry_after=45)
    await coordinator.async_refresh()
    assert coordinator.last_exception.retry_after == pytest.approx(45)
    assert coordinator._unsub_refresh is not None
    assert float(hass.states.get(entity_id).state) == pytest.approx(3.0)

    FakeElOverblikClient.series_error = ElOverblikApiError("down")
    await coordinator.async_refresh()
    assert coordinator.last_exception.retry_after == pytest.approx(60)
    assert float(hass.states.get(entity_id).state) == pytest.approx(3.0)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._shutdown_requested
    assert coordinator._unsub_refresh is None
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_unload_cancels_the_initial_refresh(hass, clock, gate) -> None:
    """Unloading while the first request is waiting cancels that task."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 3.0)
    ]
    entry = _entry(hass, CONSUMPTION)
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert gate.started.is_set()
    coordinator = entry.runtime_data.coordinator
    assert await hass.config_entries.async_unload(entry.entry_id)
    gate.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._shutdown_requested
    assert FakeElOverblikClient.calls == []
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_reload_cancels_the_old_refresh_and_applies_options(
    hass, clock, gate
) -> None:
    """A reload drops the in-flight fetch and the new entry uses the new options."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 3.0)
    ]
    entry = _entry(hass, CONSUMPTION)
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(entry.entry_id)
    old = entry.runtime_data.coordinator
    assert gate.started.is_set()
    assert FakeElOverblikClient.calls == []

    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_SCAN_INTERVAL_HOURS: 12,
            CONF_HISTORY_DAYS: 30,
            CONF_IMPORT_STATISTICS: False,
        },
    )
    await hass.async_block_till_done()
    assert old._shutdown_requested
    renewed = entry.runtime_data.coordinator
    assert renewed is not old
    assert renewed.scan_interval_hours == 12
    assert FakeElOverblikClient.calls == []

    gate.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert renewed.last_update_success
    assert float(
        hass.states.get(
            _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
        ).state
    ) == pytest.approx(3.0)
