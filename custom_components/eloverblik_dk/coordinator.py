"""Data update coordinator for ElOverblik metering points."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ElOverblikApiError,
    ElOverblikAuthError,
    ElOverblikClient,
    ElOverblikRateLimitError,
    EnergyReading,
    MeteringPoint,
)
from .const import (
    AGGREGATION_ACTUAL,
    CONF_HISTORY_DAYS,
    CONF_IMPORT_STATISTICS,
    CONF_SCAN_INTERVAL_HOURS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    MAX_HISTORY_DAYS,
    MAX_SCAN_INTERVAL_HOURS,
    MIN_HISTORY_DAYS,
    MIN_SCAN_INTERVAL_HOURS,
    NAME,
    RETRY_BACKOFF_SECONDS,
    STORAGE_COVERED_FROM,
    STORAGE_POINTS,
    STORAGE_VERSION,
    STORAGE_YEAR,
    TRAILING_REFRESH_DAYS,
    earliest_history_date,
)
from .duplicates import find_duplicate_points
from .helpers import (
    async_update_duplicate_issues,
    ha_time_zone,
    selected_points,
)
from .statistics import (
    ImportMode,
    StatisticLookupError,
    UsageSummary,
    async_import_meter_statistics,
    async_last_statistic_start,
    clear_statistic_rebuild,
    history_cutoff,
    statistic_id_for,
    statistic_rebuild_requested,
    summarize_usage,
)

_LOGGER = logging.getLogger(__name__)


def current_time(tz: ZoneInfo) -> datetime:
    """Return the current time in ``tz``. Tests replace this clock."""
    return datetime.now(tz)


def storage_key(entry_id: str) -> str:
    """Return the ``.storage`` key that holds one entry's backfill marker."""
    return f"{DOMAIN}.{entry_id}"


@dataclass(frozen=True, slots=True)
class PointState:
    """The latest summary for one selected metering point."""

    point: MeteringPoint
    summary: UsageSummary


@dataclass(frozen=True, slots=True)
class ElOverblikData:
    """Coordinator payload. Raw readings stay on the coordinator, not in state."""

    points: dict[str, PointState]


@dataclass(slots=True)
class ElOverblikRuntime:
    """Objects kept on the config entry while it is loaded."""

    client: ElOverblikClient
    coordinator: ElOverblikCoordinator


class ElOverblikCoordinator(DataUpdateCoordinator[ElOverblikData]):
    """Poll ElOverblik and keep the last good snapshot when the API backs off.

    Only what is needed is fetched. The sensors need the current calendar
    year once, and after that the trailing two weeks. The year's readings and
    the latest summary are stored in ``.storage`` with the statistics marker,
    so a restart loads them and only asks for those two weeks. The statistics
    need the configured history window only until it has been written once.
    That is remembered per metering point as the first day the window covered
    (``covered_from``), so a restart does not download several years again.
    After that, statistics need only the hours after the newest stored one,
    plus the trailing window that is checked for DataHub corrections.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ElOverblikClient,
    ) -> None:
        """Create a coordinator that polls on the configured interval."""
        self.entry = entry
        self.client = client
        self._readings: dict[str, dict[datetime, EnergyReading]] = {}
        self._year_loaded: int | None = None
        self._force_rebuild = False
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        self._store_loaded = False
        self._covered_from: dict[str, date] | None = None
        self._retry_attempt = 0
        self.statistics_failed = False
        self.last_fetch_window: tuple[date, date] | None = None
        # Redundant point id -> the point with the same values that is kept.
        self.duplicates: dict[str, str] = {}
        super().__init__(
            hass,
            _LOGGER,
            name=NAME,
            update_interval=timedelta(hours=self.scan_interval_hours),
            config_entry=entry,
        )

    @property
    def scan_interval_hours(self) -> int:
        """Return the polling interval, clamped to the supported range."""
        return _clamped_int(
            self.entry.options.get(
                CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS
            ),
            default=DEFAULT_SCAN_INTERVAL_HOURS,
            minimum=MIN_SCAN_INTERVAL_HOURS,
            maximum=MAX_SCAN_INTERVAL_HOURS,
        )

    @property
    def history_days(self) -> int:
        """Return how many days of statistics to import on the first run."""
        return _clamped_int(
            self.entry.options.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
            default=DEFAULT_HISTORY_DAYS,
            minimum=MIN_HISTORY_DAYS,
            maximum=MAX_HISTORY_DAYS,
        )

    @property
    def import_statistics(self) -> bool:
        """Return whether Energy dashboard statistics should be written."""
        return bool(self.entry.options.get(CONF_IMPORT_STATISTICS, True))

    @property
    def covered_from(self) -> dict[str, date]:
        """Return the first day each point's statistics window was written from."""
        return dict(self._covered_from or {})

    @property
    def cached_reading_count(self) -> int:
        """Return how many readings are held in memory."""
        return sum(len(bucket) for bucket in self._readings.values())

    async def async_rebuild_statistics(self) -> None:
        """Fetch the full history window and rewrite its long-term statistics."""
        self._start_rebuild()
        await self.async_refresh()
        if not self.last_update_success or self.statistics_failed:
            message = "ElOverblik could not rebuild statistics"
            if self.last_exception is not None:
                message = f"{message}: {self.last_exception}"
            raise HomeAssistantError(message)

    def _start_rebuild(self) -> None:
        self._force_rebuild = True
        self._readings.clear()
        self._year_loaded = None

    async def _async_update_data(self) -> ElOverblikData:
        """Fetch metering data. Rate limits and outages keep the previous data."""
        selected = self._selected_points()
        if not selected:
            raise UpdateFailed("No metering points are selected")
        await self.async_load_cache()
        if self.import_statistics and statistic_rebuild_requested(
            self.hass, self.entry.entry_id
        ):
            self._start_rebuild()
        self.statistics_failed = False
        live = await self._guard(self.client.async_get_metering_points())
        by_id = {point.metering_point_id: point for point in live}
        points = [by_id.get(point.metering_point_id, point) for point in selected]
        zone = ha_time_zone(self.hass)
        now = current_time(zone)
        today = now.date()
        cutoff = history_cutoff(now, zone, self.history_days)
        write_statistics = self.import_statistics or self._force_rebuild
        modes: dict[str, ImportMode | None] = {}
        statistic_starts: list[date] = []
        if write_statistics:
            for point in points:
                mode, start = await self._plan_point(point, cutoff, today, zone)
                modes[point.metering_point_id] = mode
                if start is not None:
                    statistic_starts.append(start)
        start, end = self._fetch_window(today, statistic_starts)
        self.last_fetch_window = (start, end)
        readings = await self._guard(
            self.client.async_get_time_series(
                [point.metering_point_id for point in points],
                start,
                end,
                directions={
                    point.metering_point_id: point.direction for point in points
                },
                aggregation=AGGREGATION_ACTUAL,
            )
        )
        self._merge(readings)
        self._year_loaded = today.year
        states: dict[str, PointState] = {}
        statistics_ok = True
        for point in points:
            point_id = point.metering_point_id
            cached = list(self._readings.get(point_id, {}).values())
            summary = summarize_usage(cached, now=now, tz=zone)
            states[point_id] = PointState(point=point, summary=summary)
            if not write_statistics:
                continue
            mode = modes.get(point_id)
            if mode is None:
                statistics_ok = False
                continue
            try:
                written = await async_import_meter_statistics(
                    self.hass,
                    point,
                    cached,
                    history_days=self.history_days,
                    now=now,
                    tz=zone,
                    mode=mode,
                )
            except Exception:
                statistics_ok = False
                _LOGGER.exception(
                    "Failed to import long-term statistics for %s", point_id
                )
                continue
            if written < 0:
                statistics_ok = False
            elif mode != "append":
                assert self._covered_from is not None
                self._covered_from[point_id] = cutoff
        if self._force_rebuild and statistics_ok:
            self._force_rebuild = False
            clear_statistic_rebuild(self.hass, self.entry.entry_id)
        self.statistics_failed = not statistics_ok
        self._check_duplicates(points, now)
        self._prune(today, zone)
        self._drop_unselected_readings()
        try:
            await self._async_save_store(states)
        except Exception:
            _LOGGER.warning("Could not store the ElOverblik cache", exc_info=True)
        self._retry_attempt = 0
        latest = [
            state.summary.latest_data_date
            for state in states.values()
            if state.summary.latest_data_date is not None
        ]
        _LOGGER.debug(
            "Updated %s ElOverblik metering points from %s; latest data date %s",
            len(states),
            start.isoformat(),
            max(latest).isoformat() if latest else "unknown",
        )
        return ElOverblikData(points=states)

    async def _plan_point(
        self,
        point: MeteringPoint,
        cutoff: date,
        today: date,
        zone: ZoneInfo,
    ) -> tuple[ImportMode | None, date | None]:
        """Return the import mode for one point and the first day it needs.

        ``None`` as the mode means the recorder could not be read; that point
        skips statistics on this poll and is retried on the next one.
        """
        if self._force_rebuild:
            return "rebuild", cutoff
        point_id = point.metering_point_id
        try:
            last_start = await async_last_statistic_start(
                self.hass, statistic_id_for(point_id)
            )
        except StatisticLookupError:
            _LOGGER.warning(
                "Recorder statistics for %s are not readable yet; "
                "trying again on the next update",
                point_id,
            )
            return None, None
        covered = (self._covered_from or {}).get(point_id)
        if covered is None or cutoff < covered:
            return "auto", cutoff
        trailing = today - timedelta(days=TRAILING_REFRESH_DAYS)
        if last_start is None:
            # The window was already tried and DataHub had nothing for it, or
            # the statistic was deleted by hand. Write whatever is new without
            # downloading the whole window again on every poll.
            return "auto", trailing
        return "append", min(trailing, last_start.astimezone(zone).date())

    def _selected_points(self) -> list[MeteringPoint]:
        return selected_points(self.entry)

    def _check_duplicates(self, points: list[MeteringPoint], now: datetime) -> None:
        """Warn, through a fixable repair, about points with identical data."""
        if len(points) < 2:
            return
        result = find_duplicate_points(
            points,
            {
                point_id: list(bucket.values())
                for point_id, bucket in self._readings.items()
            },
            now=now,
        )
        self.duplicates = {
            finding.remove.metering_point_id: finding.keep.metering_point_id
            for finding in result.findings
        }
        for finding in result.findings:
            _LOGGER.debug(
                "Metering point %s (%s) reports the same values as %s (%s)",
                finding.remove.metering_point_id,
                finding.remove.type_of_mp,
                finding.keep.metering_point_id,
                finding.keep.type_of_mp,
            )
        async_update_duplicate_issues(self.hass, self.entry, result)

    def _fetch_window(
        self, today: date, statistic_starts: list[date]
    ) -> tuple[date, date]:
        """Return the inclusive range to request.

        The sensors need 1 January the first time in a process (or a year),
        and after that the trailing two weeks. Statistics add the start each
        point needs. The range never starts before DataHub's retention of the
        previous five calendar years plus the current year.
        """
        if self._year_loaded != today.year:
            sensor_start = date(today.year, 1, 1)
        else:
            sensor_start = today - timedelta(days=TRAILING_REFRESH_DAYS)
        start = min([sensor_start, *statistic_starts])
        return max(start, earliest_history_date(today)), today

    def _merge(self, readings: list[EnergyReading]) -> None:
        for reading in readings:
            bucket = self._readings.setdefault(reading.metering_point_id, {})
            bucket[reading.start] = reading

    def _prune(self, today: date, zone: ZoneInfo) -> None:
        """Drop readings the sensors and the next poll no longer need.

        A multi-year backfill is written once; keeping it in memory would only
        make every later poll slower.
        """
        keep_from_day = min(
            date(today.year, 1, 1), today - timedelta(days=TRAILING_REFRESH_DAYS)
        )
        keep_from = datetime.combine(keep_from_day, datetime.min.time(), tzinfo=zone)
        for point_id, bucket in self._readings.items():
            self._readings[point_id] = {
                start: reading
                for start, reading in bucket.items()
                if start >= keep_from
            }

    async def async_load_cache(self) -> None:
        """Load the statistics marker and the saved year, if this process has not.

        Files written before the year cache, or with keys this version does not
        use, load as far as they can. A metering point that is no longer
        selected is dropped from the year cache and the file is rewritten.
        ``covered_from`` is kept, including for a point that was deselected, so
        selecting it again does not download its statistics history again.
        """
        if self._store_loaded:
            return
        self._store_loaded = True
        try:
            loaded = await self._store.async_load()
        except Exception:
            _LOGGER.warning("Could not read the ElOverblik cache", exc_info=True)
            loaded = None
        stored = loaded if isinstance(loaded, dict) else {}
        self._covered_from = _parse_covered(stored.get(STORAGE_COVERED_FROM))
        removed = self._restore_year_cache(stored)
        if removed:
            try:
                await self._async_save_store()
            except Exception:
                _LOGGER.warning("Could not store the ElOverblik cache", exc_info=True)
        _LOGGER.debug(
            "Loaded ElOverblik cache for %s: year %s, %s readings",
            self.entry.entry_id,
            self._year_loaded,
            self.cached_reading_count,
        )

    def _restore_year_cache(self, stored: dict[str, Any]) -> bool:
        """Restore this year's readings. Return True when a point was dropped.

        The year counts as loaded when the stored year is the current one,
        every selected point is in the cache, and at least one reading was
        restored. A point added later is missing from the cache, so the next
        fetch still starts on 1 January and picks the new point up.
        """
        raw_points = stored.get(STORAGE_POINTS)
        if not isinstance(raw_points, dict):
            return False
        zone = ha_time_zone(self.hass)
        now = current_time(zone)
        today = now.date()
        raw_year = stored.get(STORAGE_YEAR)
        year_matches = (
            isinstance(raw_year, int)
            and not isinstance(raw_year, bool)
            and raw_year == today.year
        )
        selected = {point.metering_point_id: point for point in self._selected_points()}
        removed = any(point_id not in selected for point_id in raw_points)
        if not year_matches:
            return removed

        states: dict[str, PointState] = {}
        restored_any = False
        complete = bool(selected)
        for point_id, point in selected.items():
            payload = raw_points.get(point_id)
            if not isinstance(payload, dict):
                complete = False
                continue
            readings = _parse_readings(
                point_id, payload.get("readings"), zone, today.year
            )
            if readings:
                restored_any = True
                bucket = self._readings.setdefault(point_id, {})
                for reading in readings:
                    bucket[reading.start] = reading
                states[point_id] = PointState(
                    point=point,
                    summary=summarize_usage(readings, now=now, tz=zone),
                )
                continue
            raw_readings = payload.get("readings")
            if isinstance(raw_readings, list) and raw_readings:
                # Something was stored, but none of it could be read.
                complete = False
            summary = _parse_summary(payload.get("summary"))
            if summary is not None and _summary_has_value(summary):
                states[point_id] = PointState(point=point, summary=summary)
        if complete and restored_any:
            self._year_loaded = today.year
        if states:
            self.data = ElOverblikData(points=states)
        return removed

    def _drop_unselected_readings(self) -> None:
        """Forget readings for metering points the user has turned off."""
        selected = {point.metering_point_id for point in self._selected_points()}
        for point_id in list(self._readings):
            if point_id not in selected:
                del self._readings[point_id]

    async def _async_save_store(
        self, states: dict[str, PointState] | None = None
    ) -> None:
        """Write the marker and the current year's snapshot.

        Unknown keys from an older file are left out, which is the upgrade.
        ``covered_from`` is written back unchanged apart from new days.
        """
        if states is None and self.data is not None:
            states = self.data.points
        states = states or {}
        selected = {point.metering_point_id: point for point in self._selected_points()}
        points_out: dict[str, Any] = {}
        for point_id, point in selected.items():
            state = states.get(point_id)
            stored_point = state.point if state is not None else point
            bucket = self._readings.get(point_id, {})
            payload: dict[str, Any] = {
                "point": stored_point.as_dict(),
                "readings": [
                    _reading_to_dict(reading)
                    for _, reading in sorted(bucket.items(), key=lambda item: item[0])
                ],
            }
            if state is not None:
                payload["summary"] = _summary_to_dict(state.summary)
            points_out[point_id] = payload
        data: dict[str, Any] = {
            STORAGE_COVERED_FROM: {
                point_id: day.isoformat()
                for point_id, day in (self._covered_from or {}).items()
            },
            STORAGE_POINTS: points_out,
        }
        if isinstance(self._year_loaded, int):
            data[STORAGE_YEAR] = self._year_loaded
        await self._store.async_save(data)

    def _retry_delay(self, explicit: float | None) -> float:
        """Return how long to wait before the next fetch.

        A positive ``Retry-After`` from ElOverblik is used as given. Otherwise
        the wait grows from one minute to ten and stays there. A later success
        starts the sequence over.
        """
        if explicit is not None and explicit > 0:
            return float(explicit)
        index = min(self._retry_attempt, len(RETRY_BACKOFF_SECONDS) - 1)
        delay = RETRY_BACKOFF_SECONDS[index]
        self._retry_attempt += 1
        return float(delay)

    async def _guard(self, awaitable: Any) -> Any:
        try:
            return await awaitable
        except ElOverblikAuthError as err:
            raise ConfigEntryAuthFailed(
                "ElOverblik rejected the refresh token"
            ) from err
        except ElOverblikRateLimitError as err:
            explicit = (
                err.retry_after if err.retry_after and err.retry_after > 0 else None
            )
            raise UpdateFailed(
                "ElOverblik is rate limiting requests",
                retry_after=self._retry_delay(explicit),
            ) from err
        except ElOverblikApiError as err:
            raise UpdateFailed(str(err), retry_after=self._retry_delay(None)) from err


def _clamped_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(number, maximum))


def _parse_covered(raw: Any) -> dict[str, date]:
    """Read ``covered_from``. Bad dates and a missing key are skipped."""
    covered: dict[str, date] = {}
    if not isinstance(raw, dict):
        return covered
    for point_id, value in raw.items():
        try:
            covered[str(point_id)] = date.fromisoformat(str(value))
        except (TypeError, ValueError):
            continue
    return covered


def _parse_readings(
    point_id: str, raw: Any, zone: ZoneInfo, year: int
) -> list[EnergyReading]:
    """Read stored intervals for ``year``. Broken items are skipped."""
    if not isinstance(raw, list):
        return []
    parsed: list[EnergyReading] = []
    for item in raw:
        reading = _parse_reading(point_id, item)
        if reading is None:
            continue
        local_day = reading.start.astimezone(zone).date()
        if local_day.year != year:
            continue
        parsed.append(reading)
    return parsed


def _parse_reading(point_id: str, raw: Any) -> EnergyReading | None:
    if not isinstance(raw, dict):
        return None
    start = _parse_datetime(raw.get("start"))
    duration = _parse_duration(raw.get("duration"))
    kwh = _parse_float(raw.get("kwh"))
    if start is None or duration is None or kwh is None:
        return None
    quality = raw.get("quality")
    business_type = raw.get("business_type")
    return EnergyReading(
        metering_point_id=str(raw.get("metering_point_id") or point_id),
        start=start,
        duration=duration,
        kwh=kwh,
        quality=quality if isinstance(quality, str) and quality else None,
        business_type=(
            business_type if isinstance(business_type, str) and business_type else None
        ),
    )


def _parse_summary(raw: Any) -> UsageSummary | None:
    if not isinstance(raw, dict):
        return None
    resolution = raw.get("latest_resolution")
    return UsageSummary(
        latest_data_date=_parse_date(raw.get("latest_data_date")),
        day_total_kwh=_parse_float(raw.get("day_total_kwh")),
        month_total_kwh=_parse_float(raw.get("month_total_kwh")),
        year_total_kwh=_parse_float(raw.get("year_total_kwh")),
        latest_hour_start=_parse_datetime(raw.get("latest_hour_start")),
        latest_hour_kwh=_parse_float(raw.get("latest_hour_kwh")),
        latest_interval_start=_parse_datetime(raw.get("latest_interval_start")),
        latest_interval_end=_parse_datetime(raw.get("latest_interval_end")),
        latest_interval_kwh=_parse_float(raw.get("latest_interval_kwh")),
        latest_resolution=(
            resolution if isinstance(resolution, str) and resolution else None
        ),
    )


def _summary_has_value(summary: UsageSummary) -> bool:
    return any(
        value is not None
        for value in (
            summary.latest_data_date,
            summary.day_total_kwh,
            summary.month_total_kwh,
            summary.year_total_kwh,
            summary.latest_hour_kwh,
            summary.latest_interval_kwh,
        )
    )


def _reading_to_dict(reading: EnergyReading) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "start": reading.start.isoformat(),
        "duration": reading.duration.total_seconds(),
        "kwh": reading.kwh,
    }
    if reading.quality:
        payload["quality"] = reading.quality
    if reading.business_type:
        payload["business_type"] = reading.business_type
    return payload


def _summary_to_dict(summary: UsageSummary) -> dict[str, Any]:
    return {
        "latest_data_date": _iso_date(summary.latest_data_date),
        "day_total_kwh": summary.day_total_kwh,
        "month_total_kwh": summary.month_total_kwh,
        "year_total_kwh": summary.year_total_kwh,
        "latest_hour_start": _iso_datetime(summary.latest_hour_start),
        "latest_hour_kwh": summary.latest_hour_kwh,
        "latest_interval_start": _iso_datetime(summary.latest_interval_start),
        "latest_interval_end": _iso_datetime(summary.latest_interval_end),
        "latest_interval_kwh": summary.latest_interval_kwh,
        "latest_resolution": summary.latest_resolution,
    }


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_duration(value: Any) -> timedelta | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        try:
            seconds = float(value)
        except ValueError:
            return None
    else:
        return None
    if seconds <= 0:
        return None
    return timedelta(seconds=seconds)


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iso_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _iso_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
