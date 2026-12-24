"""Shared helpers for the GeoSphere Austria Dataset API clients."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from numbers import Real
from sys import version_info
from typing import Any, TypeVar

import aiohttp
from aiohttp.hdrs import USER_AGENT

from . import __version__
from .exceptions import ZamgApiError, ZamgNoDataError

if version_info >= (3, 11):
    from asyncio import timeout
else:
    from async_timeout import timeout

CLIENT_AGENT = (
    f"Python/{version_info[0]}.{version_info[1]} "
    f"+https://github.com/killer0071234/python-zamg python-zamg/{__version__}"
)

_ClientT = TypeVar("_ClientT", bound="DatasetClient")


class DatasetClient:
    """Session handling and requests shared by the Dataset API clients."""

    request_timeout: float = 8.0
    verify_ssl: bool | None = None

    def __init__(self, session: aiohttp.ClientSession | None = None) -> None:
        """Initialize the client."""
        self.session = session
        self._close_session = False
        self.headers = {USER_AGENT: CLIENT_AGENT}

    def _get_session(self) -> aiohttp.ClientSession:
        """Return the injected session or lazily create an owned session."""
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._close_session = True
        return self.session

    async def _get_json(self, url: str, params: Mapping[str, str]) -> object:
        """Request a dataset and return the decoded JSON response."""
        session = self._get_session()
        request_options: dict[str, Any] = {"params": params, "headers": self.headers}
        if self.verify_ssl is not None:
            request_options["ssl"] = self.verify_ssl

        try:
            async with timeout(self.request_timeout):
                async with session.get(url, **request_options) as response:
                    body = await response.read()
                    if not 200 <= response.status < 300:
                        message = f"Got status {response.status} from GeoSphere Austria"
                        rate_limit_reset = None
                        if response.status == 429:
                            rate_limit_reset = parse_rate_limit_reset(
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
            return json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ZamgNoDataError(exc) from exc

    async def close(self) -> None:
        """Close an internally created session."""
        if self.session is not None and self._close_session:
            await self.session.close()
            self.session = None
            self._close_session = False

    async def __aenter__(self: _ClientT) -> _ClientT:
        """Return the client as an asynchronous context manager."""
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        """Close an internally created session on context exit."""
        await self.close()


@dataclass(frozen=True)
class DatasetForecast:
    """Validated time series of one grid point, keyed by API parameter name."""

    reference_time: datetime
    valid_times: tuple[datetime, ...]
    resolved_latitude: float
    resolved_longitude: float
    parameter_values: dict[str, tuple[float | None, ...]]


def validate_coordinate(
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


def parse_rate_limit_reset(value: str | None) -> int | None:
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


def parse_datetime(value: object, name: str) -> datetime:
    """Parse and require a timezone-aware ISO timestamp."""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")
    return parsed


def optional_number(value: object, name: str) -> float | None:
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


def parse_forecast(
    payload: object, expected_units: Mapping[str, str]
) -> DatasetForecast:
    """Validate a forecast response with the expected parameters and units."""
    try:
        if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
            raise ValueError("forecast response is not a FeatureCollection")

        reference_time = parse_datetime(payload["reference_time"], "reference_time")
        timestamps = payload["timestamps"]
        if not isinstance(timestamps, list) or not timestamps:
            raise ValueError("timestamps must be a non-empty array")
        valid_times = tuple(
            parse_datetime(value, "forecast timestamp") for value in timestamps
        )
        if any(
            current <= previous
            for previous, current in zip(valid_times, valid_times[1:])
        ):
            raise ValueError("forecast timestamps must be strictly increasing")

        resolved_latitude, resolved_longitude, parameter_values = _parse_feature(
            payload, len(valid_times), expected_units
        )
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ZamgNoDataError(exc) from exc

    return DatasetForecast(
        reference_time=reference_time,
        valid_times=valid_times,
        resolved_latitude=resolved_latitude,
        resolved_longitude=resolved_longitude,
        parameter_values=parameter_values,
    )


def _parse_feature(
    payload: dict[str, object],
    expected_length: int,
    expected_units: Mapping[str, str],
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
    resolved_longitude = validate_coordinate(
        coordinates[0], "resolved longitude", -180.0, 180.0
    )
    resolved_latitude = validate_coordinate(
        coordinates[1], "resolved latitude", -90.0, 90.0
    )

    properties = feature["properties"]
    if not isinstance(properties, dict):
        raise ValueError("forecast properties must be an object")
    parameters = properties["parameters"]
    if not isinstance(parameters, dict):
        raise ValueError("forecast parameters must be an object")
    parameter_values = {
        name: _parse_parameter(parameters, name, expected_length, unit)
        for name, unit in expected_units.items()
    }
    return resolved_latitude, resolved_longitude, parameter_values


def _parse_parameter(
    parameters: dict[str, object], name: str, expected_length: int, expected_unit: str
) -> tuple[float | None, ...]:
    """Validate one required parameter and return normalized values."""
    parameter = parameters[name]
    if not isinstance(parameter, dict):
        raise ValueError(f"parameter {name} must be an object")
    if parameter.get("unit") != expected_unit:
        raise ValueError(f"parameter {name} has an unexpected unit")
    data = parameter.get("data")
    if not isinstance(data, list) or len(data) != expected_length:
        raise ValueError(f"parameter {name} data length does not match timestamps")
    return tuple(optional_number(value, name) for value in data)
