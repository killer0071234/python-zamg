"""GeoSphere Austria numerical weather prediction client."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from numbers import Real
from sys import version_info
from typing import Any

import aiohttp
from aiohttp.hdrs import USER_AGENT

from . import __version__
from .exceptions import ZamgApiError, ZamgNoDataError

if version_info >= (3, 11):
    from asyncio import timeout
else:
    from async_timeout import timeout

FORECAST_URL = (
    "https://dataset.api.hub.geosphere.at/v1/timeseries/forecast/nwp-v2-1h-1km"
)
FORECAST_PARAMETERS = (
    "10fg",
    "10u",
    "10v",
    "2r",
    "2t",
    "cape",
    "msl",
    "pt",
    "rain",
    "sf",
    "snowlmt",
    "ssrd",
    "sund",
    "sy",
    "tcc",
    "tp",
)
EXPECTED_UNITS = {
    "10fg": "m s-1",
    "10u": "m s-1",
    "10v": "m s-1",
    "2r": "%",
    "2t": "degree Celsius",
    "cape": "m2 s-2",
    "msl": "Pa",
    "pt": "1",
    "rain": "kg m-2",
    "sf": "kg m-2",
    "snowlmt": "m",
    "ssrd": "W m-2",
    "sund": "s",
    "sy": "1",
    "tcc": "%",
    "tp": "kg m-2",
}
FORECAST_INTERVAL = timedelta(hours=1)
CLIENT_AGENT = (
    f"Python/{version_info[0]}.{version_info[1]} "
    f"+https://github.com/killer0071234/python-zamg python-zamg/{__version__}"
)


@dataclass(frozen=True)
class NwpForecastRecord:
    """One hourly NWP forecast record in GeoSphere API native units."""

    valid_time: datetime
    wind_gust: float | None
    wind_u: float | None
    wind_v: float | None
    relative_humidity: float | None
    temperature: float | None
    convective_available_potential_energy: float | None
    mean_sea_level_pressure: float | None
    severe_precipitation_type: float | None
    rainfall: float | None
    snowfall: float | None
    snow_limit: float | None
    surface_global_radiation: float | None
    sunshine_duration: float | None
    symbol: float | None
    cloud_cover: float | None
    precipitation: float | None

    @property
    def wind_speed(self) -> float | None:
        """Return the wind speed in m/s from the wind components.

        Returns None when a wind component is missing.
        """
        if self.wind_u is None or self.wind_v is None:
            return None
        return math.hypot(self.wind_u, self.wind_v)

    @property
    def wind_bearing(self) -> float | None:
        """Return the meteorological wind direction in degrees.

        This is the direction the wind blows from, clockwise from north
        (0 = north, 90 = east), in the range 0 to below 360. Returns None
        when a wind component is missing or the air is calm, because calm
        air has no direction.
        """
        if self.wind_u is None or self.wind_v is None:
            return None
        if self.wind_u == 0 and self.wind_v == 0:
            return None
        bearing = math.degrees(math.atan2(-self.wind_u, -self.wind_v)) % 360.0
        # A tiny negative angle rounds up to 360 in the modulo above.
        return 0.0 if bearing >= 360.0 else bearing


@dataclass(frozen=True)
class NwpForecast:
    """A coordinate-based NWP forecast."""

    reference_time: datetime
    requested_latitude: float
    requested_longitude: float
    resolved_latitude: float
    resolved_longitude: float
    records: tuple[NwpForecastRecord, ...]

    def current_record(self, now: datetime | None = None) -> NwpForecastRecord | None:
        """Return the record for the hour that contains ``now``.

        This is the latest record whose ``valid_time`` is at or before
        ``now``, so between 13:00 and 14:00 it is the 13:00 record. Returns
        None when ``now`` is before the first record or at least one hour
        after the last one. ``now`` defaults to the current time and must be
        timezone-aware.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        current = None
        for record in self.records:
            if record.valid_time > now:
                break
            current = record
        if current is None or now >= current.valid_time + FORECAST_INTERVAL:
            return None
        return current

    def is_daytime(self, record: NwpForecastRecord) -> bool | None:
        """Return whether the sun shines in the hour that starts at the record.

        The decision uses the global radiation (``ssrd``) forecast by
        GeoSphere Austria: the hour is daytime when it is above 0, and
        night when it is 0. The radiation of a record is the mean of the
        hour that ends at its time, so the hour that starts at ``record``
        is described by the next record. Returns None when there is no
        record one hour later or its radiation is missing.
        """
        target = record.valid_time + FORECAST_INTERVAL
        for candidate in self.records:
            if candidate.valid_time == target:
                if candidate.surface_global_radiation is None:
                    return None
                return candidate.surface_global_radiation > 0
            if candidate.valid_time > target:
                break
        return None


class NwpClient:
    """Asynchronous client for GeoSphere Austria NWP v2 forecasts."""

    request_timeout: float = 8.0
    verify_ssl: bool | None = None

    def __init__(self, session: aiohttp.ClientSession | None = None) -> None:
        """Initialize the NWP client."""
        self.session = session
        self._close_session = False
        self.headers = {USER_AGENT: CLIENT_AGENT}

    async def get_forecast(self, *, latitude: float, longitude: float) -> NwpForecast:
        """Return an hourly forecast for the nearest model grid point."""
        requested_latitude = _validate_coordinate(latitude, "latitude", -90.0, 90.0)
        requested_longitude = _validate_coordinate(
            longitude, "longitude", -180.0, 180.0
        )
        session = self._get_session()
        request_options: dict[str, Any] = {
            "params": {
                "parameters": ",".join(FORECAST_PARAMETERS),
                "lat_lon": f"{requested_latitude},{requested_longitude}",
            },
            "headers": self.headers,
        }
        if self.verify_ssl is not None:
            request_options["ssl"] = self.verify_ssl

        try:
            async with timeout(self.request_timeout):
                async with session.get(FORECAST_URL, **request_options) as response:
                    body = await response.read()
                    if not 200 <= response.status < 300:
                        message = f"Got status {response.status} from GeoSphere Austria"
                        rate_limit_reset = None
                        if response.status == 429:
                            rate_limit_reset = _parse_rate_limit_reset(
                                response.headers.get("ratelimit-reset")
                            )
                            if rate_limit_reset is not None:
                                message += (
                                    f"; rate limit resets in {rate_limit_reset} seconds"
                                )
                        raise ZamgApiError(
                            message,
                            status_code=response.status,
                            rate_limit_reset=rate_limit_reset,
                        )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ZamgApiError(exc) from exc

        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ZamgNoDataError(exc) from exc

        return _parse_forecast(
            payload,
            requested_latitude=requested_latitude,
            requested_longitude=requested_longitude,
        )

    def _get_session(self) -> aiohttp.ClientSession:
        """Return the injected session or lazily create an owned session."""
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._close_session = True
        return self.session

    async def close(self) -> None:
        """Close an internally created session."""
        if self.session is not None and self._close_session:
            await self.session.close()
            self.session = None
            self._close_session = False

    async def __aenter__(self) -> NwpClient:
        """Return the client as an asynchronous context manager."""
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        """Close an internally created session on context exit."""
        await self.close()


def _validate_coordinate(
    value: object, name: str, minimum: float, maximum: float
) -> float:
    """Validate and normalize a coordinate supplied by a caller."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a real number")
    try:
        normalized = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be between {minimum} and {maximum}") from exc
    if not math.isfinite(normalized) or not minimum <= normalized <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return normalized


def _parse_rate_limit_reset(value: str | None) -> int | None:
    """Parse a non-negative reset delay without masking an HTTP error."""
    if value is None:
        return None
    normalized = value.strip()
    if not normalized or not normalized.isascii() or not normalized.isdecimal():
        return None
    try:
        return int(normalized)
    except ValueError:
        return None


def _parse_forecast(
    payload: object, *, requested_latitude: float, requested_longitude: float
) -> NwpForecast:
    """Parse a GeoSphere NWP v2 response into typed records."""
    try:
        if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
            raise ValueError("forecast response is not a FeatureCollection")

        reference_time = _parse_datetime(payload["reference_time"], "reference_time")
        timestamps = payload["timestamps"]
        if not isinstance(timestamps, list) or not timestamps:
            raise ValueError("timestamps must be a non-empty array")
        valid_times = tuple(
            _parse_datetime(value, "forecast timestamp") for value in timestamps
        )
        if any(
            current <= previous
            for previous, current in zip(valid_times, valid_times[1:])
        ):
            raise ValueError("forecast timestamps must be strictly increasing")

        resolved_latitude, resolved_longitude, parameter_values = _parse_feature(
            payload, len(valid_times)
        )
        records = _build_records(valid_times, parameter_values)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ZamgNoDataError(exc) from exc

    return NwpForecast(
        reference_time=reference_time,
        requested_latitude=requested_latitude,
        requested_longitude=requested_longitude,
        resolved_latitude=resolved_latitude,
        resolved_longitude=resolved_longitude,
        records=records,
    )


def _parse_feature(
    payload: dict[str, object], expected_length: int
) -> tuple[float, float, dict[str, tuple[float | None, ...]]]:
    """Parse the single requested feature and its parameter arrays."""
    features = payload["features"]
    if not isinstance(features, list) or len(features) != 1:
        raise ValueError("forecast response must contain exactly one feature")
    feature = features[0]
    if not isinstance(feature, dict):
        raise ValueError("forecast feature must be an object")

    geometry = feature["geometry"]
    if not isinstance(geometry, dict) or geometry.get("type") != "Point":
        raise ValueError("forecast geometry must be a Point")
    coordinates = geometry["coordinates"]
    if not isinstance(coordinates, list) or len(coordinates) != 2:
        raise ValueError("forecast Point must contain longitude and latitude")
    resolved_longitude = _validate_coordinate(
        coordinates[0], "resolved longitude", -180.0, 180.0
    )
    resolved_latitude = _validate_coordinate(
        coordinates[1], "resolved latitude", -90.0, 90.0
    )

    properties = feature["properties"]
    if not isinstance(properties, dict):
        raise ValueError("forecast properties must be an object")
    parameters = properties["parameters"]
    if not isinstance(parameters, dict):
        raise ValueError("forecast parameters must be an object")
    parameter_values = {
        name: _parse_parameter(parameters, name, expected_length)
        for name in FORECAST_PARAMETERS
    }
    return resolved_latitude, resolved_longitude, parameter_values


def _build_records(
    valid_times: tuple[datetime, ...],
    parameter_values: dict[str, tuple[float | None, ...]],
) -> tuple[NwpForecastRecord, ...]:
    """Build immutable hourly records from validated parameter arrays."""
    records = []
    for index, valid_time in enumerate(valid_times):
        records.append(
            NwpForecastRecord(
                valid_time=valid_time,
                wind_gust=parameter_values["10fg"][index],
                wind_u=parameter_values["10u"][index],
                wind_v=parameter_values["10v"][index],
                relative_humidity=parameter_values["2r"][index],
                temperature=parameter_values["2t"][index],
                convective_available_potential_energy=parameter_values["cape"][index],
                mean_sea_level_pressure=parameter_values["msl"][index],
                severe_precipitation_type=parameter_values["pt"][index],
                rainfall=parameter_values["rain"][index],
                snowfall=parameter_values["sf"][index],
                snow_limit=parameter_values["snowlmt"][index],
                surface_global_radiation=parameter_values["ssrd"][index],
                sunshine_duration=parameter_values["sund"][index],
                symbol=parameter_values["sy"][index],
                cloud_cover=parameter_values["tcc"][index],
                precipitation=parameter_values["tp"][index],
            )
        )
    return tuple(records)


def _parse_datetime(value: object, name: str) -> datetime:
    """Parse and require a timezone-aware ISO timestamp."""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")
    return parsed


def _parse_parameter(
    parameters: dict[str, object], name: str, expected_length: int
) -> tuple[float | None, ...]:
    """Validate one required parameter and return normalized values."""
    parameter = parameters[name]
    if not isinstance(parameter, dict):
        raise ValueError(f"parameter {name} must be an object")
    if parameter.get("unit") != EXPECTED_UNITS[name]:
        raise ValueError(f"parameter {name} has an unexpected unit")
    data = parameter.get("data")
    if not isinstance(data, list) or len(data) != expected_length:
        raise ValueError(f"parameter {name} data length does not match timestamps")
    return tuple(_optional_number(value, name) for value in data)


def _optional_number(value: object, name: str) -> float | None:
    """Return a finite number or preserve an explicit null."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"parameter {name} values must be numbers or null")
    try:
        parsed = float(value)
    except OverflowError as exc:
        raise ValueError(f"parameter {name} values must be finite") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"parameter {name} values must be finite")
    return parsed
