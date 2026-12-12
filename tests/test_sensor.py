"""Sensor and device tests for consumption and export metering points."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import eloverblik_dk
from custom_components.eloverblik_dk.api import (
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
    meter_reading_occurrence="PT15M",
    parent_metering_point_id=CONSUMPTION.metering_point_id,
)


def _reading(point: MeteringPoint, moment: datetime, kwh: float) -> EnergyReading:
    return EnergyReading(point.metering_point_id, moment, timedelta(hours=1), kwh)


@pytest.fixture
def configured_entry(hass, monkeypatch: pytest.MonkeyPatch) -> MockConfigEntry:
    """Set up two metering points against the fake client and a fixed clock."""
    FakeElOverblikClient.reset()
    FakeElOverblikClient.points = [CONSUMPTION, EXPORT]
    FakeElOverblikClient.readings = [
        _reading(CONSUMPTION, datetime(2026, 1, 15, 12, tzinfo=UTC), 4.0),
        _reading(CONSUMPTION, datetime(2026, 11, 22, 23, tzinfo=UTC), 1.5),
        _reading(CONSUMPTION, datetime(2026, 11, 23, 10, tzinfo=UTC), 2.5),
        _reading(CONSUMPTION, datetime(2026, 11, 24, 10, tzinfo=UTC), 3.0),
        _reading(EXPORT, datetime(2026, 11, 24, 9, tzinfo=UTC), 0.8),
    ]
    monkeypatch.setattr(eloverblik_dk, "ElOverblikClient", FakeElOverblikClient)
    monkeypatch.setattr(
        "custom_components.eloverblik_dk.coordinator.current_time",
        lambda tz: datetime(2026, 11, 26, 12, tzinfo=tz),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ElOverblik (DK)",
        data={
            CONF_REFRESH_TOKEN: "token",
            CONF_METERING_POINTS: [CONSUMPTION.as_dict(), EXPORT.as_dict()],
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
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


async def test_sensors_expose_consumption_and_export(hass, configured_entry) -> None:
    """Each metering point gets a device and the five requested sensors."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()

    day = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    )
    month = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_month_total")
    )
    year = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_year_total")
    )
    hour = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_latest_hour")
    )
    latest = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_latest_data_date")
    )
    export_day = hass.states.get(
        _entity_id(hass, f"{EXPORT.metering_point_id}_day_total")
    )

    assert float(day.state) == pytest.approx(3.0)
    assert day.attributes["data_date"] == "2026-11-24"
    assert day.attributes["metering_point_type"] == "consumption"
    assert day.attributes["device_class"] == "energy"
    assert "state_class" not in day.attributes

    assert float(month.state) == pytest.approx(7.0)
    assert month.attributes["state_class"] == "total_increasing"
    assert month.attributes["unit_of_measurement"] == "kWh"
    assert float(year.state) == pytest.approx(11.0)
    assert year.attributes["state_class"] == "total_increasing"

    assert float(hour.state) == pytest.approx(3.0)
    assert hour.attributes["period_start"] == "2026-11-24T10:00:00+00:00"
    assert hour.attributes["period_end"] == "2026-11-24T11:00:00+00:00"
    assert hour.attributes["resolution"] == "PT1H"
    hour_entry = er.async_get(hass).async_get(hour.entity_id)
    assert hour_entry is not None
    assert hour_entry.unique_id == f"{CONSUMPTION.metering_point_id}_latest_hour"
    assert latest.state == "2026-11-24"
    assert latest.attributes["device_class"] == "date"

    assert float(export_day.state) == pytest.approx(0.8)
    assert export_day.attributes["metering_point_type"] == "export"

    registry = er.async_get(hass)
    diagnostic = registry.async_get(latest.entity_id)
    assert diagnostic is not None
    assert diagnostic.entity_category == EntityCategory.DIAGNOSTIC

    device_reg = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(device_reg, configured_entry.entry_id)
    assert len(devices) == 2
    names = {device.name for device in devices}
    assert "Nørregade 12, 8000 Aarhus C · Forbrug" in names
    assert "Nørregade 12, 8000 Aarhus C · Salg/eksport" in names
    assert {device.manufacturer for device in devices} == {"Energinet"}


async def test_sensors_keep_last_value_when_eloverblik_is_rate_limited(
    hass, configured_entry
) -> None:
    """A later 429 leaves the previous sensor values in place."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()
    entity_id = _entity_id(hass, f"{CONSUMPTION.metering_point_id}_month_total")

    FakeElOverblikClient.series_error = ElOverblikRateLimitError("busy", retry_after=60)
    coordinator = configured_entry.runtime_data.coordinator
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state != "unavailable"
    assert float(state.state) == pytest.approx(7.0)


async def test_latest_interval_exposes_quarter_hour_resolution(
    hass, configured_entry
) -> None:
    """PT15M stays on the existing latest-hour entity and reports the quarter."""
    FakeElOverblikClient.readings = [
        EnergyReading(
            CONSUMPTION.metering_point_id,
            datetime(2026, 11, 24, 10, 30, tzinfo=UTC),
            timedelta(minutes=15),
            0.125,
        ),
        EnergyReading(
            CONSUMPTION.metering_point_id,
            datetime(2026, 11, 24, 10, 45, tzinfo=UTC),
            timedelta(minutes=15),
            0.25,
        ),
    ]
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()

    hour = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_latest_hour")
    )
    assert float(hour.state) == pytest.approx(0.25)
    assert hour.attributes["resolution"] == "PT15M"
    assert hour.attributes["period_start"] == "2026-11-24T10:45:00+00:00"
    assert hour.attributes["period_end"] == "2026-11-24T11:00:00+00:00"
    registry = er.async_get(hass)
    assert (
        registry.async_get(hour.entity_id).unique_id
        == f"{CONSUMPTION.metering_point_id}_latest_hour"
    )


async def test_rebuild_statistics_service_fetches_the_full_window(
    hass, configured_entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild action reloads the long window and rewrites every point."""
    modes: list[str] = []

    async def fake_import(hass, point, readings, **kwargs):
        del hass, point, readings
        modes.append(kwargs["mode"])
        return 0

    monkeypatch.setattr(
        "custom_components.eloverblik_dk.coordinator.async_import_meter_statistics",
        fake_import,
    )
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = configured_entry.runtime_data.coordinator
    await coordinator.async_refresh()

    assert FakeElOverblikClient.calls[-1][0] == date(2026, 11, 12)
    await hass.services.async_call(DOMAIN, "rebuild_statistics", blocking=True)
    await hass.async_block_till_done()

    assert FakeElOverblikClient.calls[-1][0] == date(2026, 1, 1)
    assert FakeElOverblikClient.calls[-1][2] == "Actual"
    assert modes == ["rebuild", "rebuild"]


PRODUCTION = MeteringPoint(
    metering_point_id="571313174000000001",
    type_of_mp="D01",
    direction="production",
    address="Nørregade 12, 8000 Aarhus C",
    meter_reading_occurrence="PT1H",
    parent_metering_point_id=CONSUMPTION.metering_point_id,
)


async def test_production_point_is_not_labelled_as_export(
    hass, configured_entry
) -> None:
    """A D01 point is its own production device with a solar icon."""
    FakeElOverblikClient.points = [CONSUMPTION, EXPORT, PRODUCTION]
    FakeElOverblikClient.readings.append(
        _reading(PRODUCTION, datetime(2026, 11, 24, 11, tzinfo=UTC), 1.2)
    )
    hass.config_entries.async_update_entry(
        configured_entry,
        data={
            **configured_entry.data,
            CONF_METERING_POINTS: [
                CONSUMPTION.as_dict(),
                # Stored by 0.2 as export; the D01 type corrects it.
                {**PRODUCTION.as_dict(), "direction": "export"},
            ],
        },
    )
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()

    day = hass.states.get(_entity_id(hass, f"{PRODUCTION.metering_point_id}_day_total"))
    assert day.attributes["metering_point_type"] == "production"
    assert day.attributes["icon"] == "mdi:solar-power"
    consumption_day = hass.states.get(
        _entity_id(hass, f"{CONSUMPTION.metering_point_id}_day_total")
    )
    assert "icon" not in consumption_day.attributes
    names = {
        device.name
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), configured_entry.entry_id
        )
    }
    assert "Nørregade 12, 8000 Aarhus C · Produktion" in names


async def test_diagnostics_redact_the_token_and_the_household(
    hass, configured_entry
) -> None:
    """Diagnostics can be pasted in a public issue."""
    from custom_components.eloverblik_dk.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done()
    result = await async_get_config_entry_diagnostics(hass, configured_entry)
    text = repr(result)
    assert "token" not in result["entry"]["data"].get(CONF_REFRESH_TOKEN, "")
    assert CONSUMPTION.metering_point_id not in text
    assert "Nørregade" not in text
    assert set(result["points"]) == {"point_1", "point_2"}
    assert result["points"]["point_1"]["type_of_mp"] == "E17"
    assert result["coordinator"]["last_fetch_window"] == ["2026-01-01", "2026-11-26"]
    assert result["coordinator"]["cached_readings"] == 5


async def test_removing_the_entry_deletes_the_backfill_marker(
    hass, configured_entry, hass_storage
) -> None:
    """The .storage file, including the year cache, goes with the entry."""
    from custom_components.eloverblik_dk.coordinator import storage_key

    key = storage_key(configured_entry.entry_id)
    hass_storage[key] = {"version": 1, "data": {"covered_from": {}}}
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert await hass.config_entries.async_setup(configured_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass_storage[key]["data"]["year"] == 2026
    assert CONSUMPTION.metering_point_id in hass_storage[key]["data"]["points"]
    assert await hass.config_entries.async_remove(configured_entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
