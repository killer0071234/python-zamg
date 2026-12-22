"""Shared helpers for the GeoSphere Austria Dataset API clients."""

from __future__ import annotations

import math
from datetime import datetime
from numbers import Real
from sys import version_info
from typing import TypeVar

import aiohttp
from aiohttp.hdrs import USER_AGENT

from . import __version__

CLIENT_AGENT = (
    f"Python/{version_info[0]}.{version_info[1]} "
    f"+https://github.com/killer0071234/python-zamg python-zamg/{__version__}"
)

_ClientT = TypeVar("_ClientT", bound="DatasetClient")


class DatasetClient:
    """Session handling shared by the Dataset API clients."""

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
