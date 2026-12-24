"""Tests for the GeoSphere Austria NWP v2 client."""

import asyncio
import copy
import json
import math
import pathlib
import sys
from datetime import datetime, timedelta
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp.client_exceptions import ServerDisconnectedError, ServerTimeoutError

from src.zamg import NwpClient, NwpForecast, NwpForecastRecord, __version__
from src.zamg.exceptions import ZamgApiError, ZamgNoDataError
from src.zamg.nwp import FORECAST_PARAMETERS

FORECAST_HOST = "dataset.api.hub.geosphere.at"
FORECAST_PATH = "/v1/timeseries/forecast/nwp-v2-1h-1km"


@pytest.fixture
def nwp_payload() -> dict:
    """Return a production-shaped sanitized NWP v2 response."""
    return json.loads(
        pathlib.Path(__file__)
        .parent.joinpath("data_nwp_forecast.json")
        .read_text(encoding="utf-8")
    )


def add_forecast_response(aresponses, payload, *, status=200, headers=None) -> None:
    """Register one forecast response."""
    if isinstance(payload, (dict, list)) and status == 200 and headers is None:
        response = payload
    else:
        response = aresponses.Response(
            text=payload if isinstance(payload, str) else json.dumps(payload),
            status=status,
            headers=headers,
        )
    aresponses.add(FORECAST_HOST, FORECAST_PATH, "GET", response=response)


@pytest.mark.asyncio
async def test_get_forecast_parses_native_v2_data(aresponses, nwp_payload) -> None:
    """Test a forecast is requested and parsed in native units."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        forecast = await client.get_forecast(latitude=47.5, longitude=14.0)

    assert isinstance(forecast, NwpForecast)
    assert isinstance(forecast.records[0], NwpForecastRecord)
    assert forecast.reference_time == datetime.fromisoformat("2026-09-26T00:00+00:00")
    assert forecast.requested_latitude == 47.5
    assert forecast.requested_longitude == 14.0
    assert forecast.resolved_latitude == 47.502
    assert forecast.resolved_longitude == 14.0045
    assert len(forecast.records) == 4

    record = forecast.records[1]
    assert record.valid_time == datetime.fromisoformat("2026-09-26T05:00+00:00")
    assert record.wind_gust == 1.3
    assert record.wind_u == -1.0
    assert record.wind_v == 0.0
    assert record.relative_humidity == 95.0
    assert record.temperature == 7.2
    assert record.convective_available_potential_energy == 5.4
    assert record.mean_sea_level_pressure == 102432.01
    assert record.severe_precipitation_type == 0.0
    assert record.rainfall == 0.001
    assert record.snowfall == 0.005
    assert record.snow_limit == 3359.8
    assert record.surface_global_radiation == 265.4
    assert record.sunshine_duration == 3587.5
    assert record.symbol == 3.0
    assert record.cloud_cover == 100.0
    assert record.precipitation == 0.006
    assert not hasattr(record, "symbol_text")
    assert not hasattr(record, "condition")

    request = aresponses.history[0].request
    assert request.query["lat_lon"] == "47.5,14.0"
    assert request.query["parameters"] == ",".join(FORECAST_PARAMETERS)
    assert FORECAST_PARAMETERS == (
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


@pytest.mark.asyncio
async def test_null_and_unknown_raw_values(aresponses, nwp_payload) -> None:
    """Test null weather values and unknown raw codes are preserved."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        forecast = await client.get_forecast(latitude=47.5, longitude=14.0)

    assert forecast.records[2].temperature is None
    assert forecast.records[2].convective_available_potential_energy is None
    assert forecast.records[2].severe_precipitation_type is None
    assert forecast.records[2].rainfall is None
    assert forecast.records[2].snowfall is None
    assert forecast.records[2].snow_limit is None
    assert forecast.records[2].surface_global_radiation is None
    assert forecast.records[2].sunshine_duration is None
    assert forecast.records[2].symbol == 99.0
    assert forecast.records[3].symbol is None


@pytest.mark.asyncio
@pytest.mark.parametrize("verify_ssl", [None, True, False])
async def test_ssl_verification_option(aresponses, nwp_payload, verify_ssl) -> None:
    """Test the SSL override is forwarded only when explicitly configured."""
    add_forecast_response(aresponses, nwp_payload)

    async with aiohttp.ClientSession() as session:
        with patch.object(session, "get", wraps=session.get) as get:
            async with NwpClient(session=session) as client:
                client.verify_ssl = verify_ssl
                forecast = await client.get_forecast(latitude=47.5, longitude=14.0)

        get.assert_called_once()
        if verify_ssl is None:
            assert "ssl" not in get.call_args.kwargs
        else:
            assert get.call_args.kwargs["ssl"] is verify_ssl

    assert len(forecast.records) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        (True, 14.0),
        (math.inf, 14.0),
        (91.0, 14.0),
        (47.5, -181.0),
        ("47.5", 14.0),
        (10**400, 14.0),
    ],
)
async def test_invalid_coordinates(latitude, longitude) -> None:
    """Test invalid caller coordinates fail before a session is created."""
    client = NwpClient()

    with pytest.raises(ValueError):
        await client.get_forecast(latitude=latitude, longitude=longitude)

    assert client.session is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("latitude", "longitude"), [(90.0, 180.0), (-90.0, -180.0)])
async def test_coordinate_limits_are_valid(
    aresponses, nwp_payload, latitude, longitude
) -> None:
    """Test coordinates exactly at the limits are accepted and requested."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        forecast = await client.get_forecast(latitude=latitude, longitude=longitude)

    assert forecast.requested_latitude == latitude
    assert forecast.requested_longitude == longitude
    request = aresponses.history[0].request
    assert request.query["lat_lon"] == f"{latitude},{longitude}"


@pytest.mark.asyncio
async def test_user_agent_is_sent(aresponses, nwp_payload) -> None:
    """Test requests identify the library and its version."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        await client.get_forecast(latitude=47.5, longitude=14.0)

    user_agent = aresponses.history[0].request.headers["User-Agent"]
    assert user_agent.endswith(f" python-zamg/{__version__}")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422, 500])
async def test_http_errors(aresponses, status) -> None:
    """Test API status failures use the public API exception."""
    add_forecast_response(aresponses, "error", status=status)

    async with NwpClient() as client:
        with pytest.raises(ZamgApiError, match=f"status {status}") as exc_info:
            await client.get_forecast(latitude=47.5, longitude=14.0)

    assert exc_info.value.status_code == status
    assert exc_info.value.rate_limit_reset is None


@pytest.mark.asyncio
async def test_rate_limit_reset_is_retained(aresponses) -> None:
    """Test a rate-limit reset is included without retrying."""
    add_forecast_response(
        aresponses,
        "rate limited",
        status=429,
        headers={"ratelimit-reset": "42"},
    )

    async with NwpClient() as client:
        with pytest.raises(ZamgApiError, match="resets in 42 seconds") as exc_info:
            await client.get_forecast(latitude=47.5, longitude=14.0)

    assert exc_info.value.status_code == 429
    assert exc_info.value.rate_limit_reset == 42
    assert len(aresponses.history) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [None, "", "-1", "+1", "1.5", "invalid"])
async def test_invalid_rate_limit_reset_is_ignored(aresponses, reset) -> None:
    """Test invalid reset metadata does not mask the rate-limit failure."""
    headers = {} if reset is None else {"ratelimit-reset": reset}
    add_forecast_response(aresponses, "rate limited", status=429, headers=headers)

    async with NwpClient() as client:
        with pytest.raises(ZamgApiError, match="status 429") as exc_info:
            await client.get_forecast(latitude=47.5, longitude=14.0)

    assert exc_info.value.status_code == 429
    assert exc_info.value.rate_limit_reset is None


@pytest.mark.asyncio
async def test_oversized_rate_limit_reset_is_ignored(aresponses) -> None:
    """Test integer conversion limits do not mask the rate-limit failure."""
    original_limit = sys.get_int_max_str_digits()
    limit = sys.int_info.str_digits_check_threshold
    sys.set_int_max_str_digits(limit)
    try:
        add_forecast_response(
            aresponses,
            "rate limited",
            status=429,
            headers={"ratelimit-reset": "9" * (limit + 1)},
        )

        async with NwpClient() as client:
            with pytest.raises(ZamgApiError, match="status 429") as exc_info:
                await client.get_forecast(latitude=47.5, longitude=14.0)

        assert exc_info.value.status_code == 429
        assert exc_info.value.rate_limit_reset is None
        assert len(aresponses.history) == 1
    finally:
        sys.set_int_max_str_digits(original_limit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [ServerTimeoutError(), ServerDisconnectedError(), asyncio.TimeoutError()],
)
async def test_transport_errors(failure) -> None:
    """Test transport failures use the public API exception."""

    class FailingSession:
        def get(self, *_args, **_kwargs):
            raise failure

    client = NwpClient(session=FailingSession())

    with pytest.raises(ZamgApiError) as exc_info:
        await client.get_forecast(latitude=47.5, longitude=14.0)

    assert exc_info.value.status_code is None
    assert exc_info.value.rate_limit_reset is None


@pytest.mark.asyncio
async def test_request_timeout_expiration() -> None:
    """Test expiration of the timeout context uses the API exception."""

    class SlowRequest:
        async def __aenter__(self):
            await asyncio.sleep(0.02)

        async def __aexit__(self, *_exc_info):
            return None

    class SlowSession:
        def get(self, *_args, **_kwargs):
            return SlowRequest()

    client = NwpClient(session=SlowSession())
    client.request_timeout = 0.001

    with pytest.raises(ZamgApiError) as exc_info:
        await client.get_forecast(latitude=47.5, longitude=14.0)

    assert exc_info.value.status_code is None
    assert exc_info.value.rate_limit_reset is None


@pytest.mark.asyncio
async def test_invalid_json(aresponses) -> None:
    """Test invalid successful JSON uses the no-data exception."""
    add_forecast_response(aresponses, "not json")

    async with NwpClient() as client:
        with pytest.raises(ZamgNoDataError):
            await client.get_forecast(latitude=47.5, longitude=14.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("unequal_array", "parameter 2t data length does not match timestamps"),
        ("missing_parameter", "msl"),
        ("unexpected_unit", "parameter tcc has an unexpected unit"),
        ("naive_timestamp", "forecast timestamp must include a timezone offset"),
        ("duplicate_timestamp", "forecast timestamps must be strictly increasing"),
        ("boolean_value", "parameter 2r values must be numbers or null"),
        ("multiple_features", "forecast response must contain exactly one feature"),
        ("invalid_grid_coordinate", "resolved longitude must be between"),
        ("naive_reference_time", "reference_time must include a timezone offset"),
        ("non_finite_value", "parameter 2t values must be finite"),
        ("overflowing_value", "parameter 2t values must be finite"),
        ("invalid_payload", "forecast response is not a FeatureCollection"),
        ("invalid_payload_type", "forecast response is not a FeatureCollection"),
        ("empty_timestamps", "timestamps must be a non-empty array"),
        ("invalid_timestamps", "timestamps must be a non-empty array"),
        ("invalid_feature", "forecast feature must be an object"),
        ("invalid_geometry", "forecast geometry must be a Point"),
        ("invalid_geometry_type", "forecast geometry must be a Point"),
        (
            "invalid_coordinates",
            "forecast Point must contain longitude and latitude",
        ),
        (
            "invalid_coordinates_length",
            "forecast Point must contain longitude and latitude",
        ),
        ("invalid_properties", "forecast properties must be an object"),
        ("invalid_parameters", "forecast parameters must be an object"),
        ("invalid_parameter", "parameter 2t must be an object"),
        ("non_string_timestamp", "forecast timestamp must be a string"),
        ("non_string_reference_time", "reference_time must be a string"),
    ],
)
async def test_malformed_successful_responses(
    aresponses, nwp_payload, mutation, message
) -> None:
    """Test malformed successful payloads fail atomically."""
    payload = copy.deepcopy(nwp_payload)
    parameters = payload["features"][0]["properties"]["parameters"]
    if mutation == "unequal_array":
        parameters["2t"]["data"].pop()
    elif mutation == "missing_parameter":
        del parameters["msl"]
    elif mutation == "unexpected_unit":
        parameters["tcc"]["unit"] = "1"
    elif mutation == "naive_timestamp":
        payload["timestamps"][0] = "2026-09-26T04:00"
    elif mutation == "duplicate_timestamp":
        payload["timestamps"][1] = payload["timestamps"][0]
    elif mutation == "boolean_value":
        parameters["2r"]["data"][0] = True
    elif mutation == "multiple_features":
        payload["features"].append(copy.deepcopy(payload["features"][0]))
    elif mutation == "invalid_grid_coordinate":
        payload["features"][0]["geometry"]["coordinates"][0] = 181.0
    elif mutation == "naive_reference_time":
        payload["reference_time"] = "2026-09-26T00:00"
    elif mutation == "non_finite_value":
        parameters["2t"]["data"][0] = math.inf
    elif mutation == "overflowing_value":
        parameters["2t"]["data"][0] = 10**400
    elif mutation == "invalid_payload":
        payload = []
    elif mutation == "invalid_payload_type":
        payload["type"] = "Feature"
    elif mutation == "empty_timestamps":
        payload["timestamps"] = []
    elif mutation == "invalid_timestamps":
        payload["timestamps"] = None
    elif mutation == "invalid_feature":
        payload["features"][0] = None
    elif mutation == "invalid_geometry":
        payload["features"][0]["geometry"] = None
    elif mutation == "invalid_geometry_type":
        payload["features"][0]["geometry"]["type"] = "LineString"
    elif mutation == "invalid_coordinates":
        payload["features"][0]["geometry"]["coordinates"] = None
    elif mutation == "invalid_coordinates_length":
        payload["features"][0]["geometry"]["coordinates"] = [14.0]
    elif mutation == "invalid_properties":
        payload["features"][0]["properties"] = None
    elif mutation == "invalid_parameters":
        payload["features"][0]["properties"]["parameters"] = None
    elif mutation == "invalid_parameter":
        parameters["2t"] = None
    elif mutation == "non_string_timestamp":
        payload["timestamps"][0] = None
    elif mutation == "non_string_reference_time":
        payload["reference_time"] = None
    add_forecast_response(aresponses, payload)

    async with NwpClient() as client:
        with pytest.raises(ZamgNoDataError, match=message):
            await client.get_forecast(latitude=47.5, longitude=14.0)


@pytest.mark.asyncio
async def test_injected_session_is_not_closed(aresponses, nwp_payload) -> None:
    """Test an injected session remains owned by its caller."""
    add_forecast_response(aresponses, nwp_payload)
    session = aiohttp.ClientSession()
    client = NwpClient(session=session)
    try:
        await client.get_forecast(latitude=47.5, longitude=14.0)
        await client.close()
        assert not session.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_owned_session_is_closed(aresponses, nwp_payload) -> None:
    """Test a lazily created session closes on context exit."""
    add_forecast_response(aresponses, nwp_payload)
    client = NwpClient()

    async with client as entered_client:
        assert entered_client is client
        await client.get_forecast(latitude=47.5, longitude=14.0)
        owned_session = client.session
        assert owned_session is not None
        assert not owned_session.closed

    assert owned_session.closed
    assert client.session is None
    await client.close()


def make_record(**values) -> NwpForecastRecord:
    """Return a record with all values None except the given ones."""
    fields = {
        name: None
        for name in NwpForecastRecord.__dataclass_fields__
        if name != "valid_time"
    }
    fields.update(values)
    fields.setdefault("valid_time", datetime.fromisoformat("2026-09-26T04:00+00:00"))
    return NwpForecastRecord(**fields)


@pytest.mark.asyncio
async def test_wind_from_parsed_components(aresponses, nwp_payload) -> None:
    """Test wind speed and bearing are derived from the parsed components."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        forecast = await client.get_forecast(latitude=47.5, longitude=14.0)

    # The fixture's wind blows from north, east, south and west.
    assert [record.wind_bearing for record in forecast.records] == [
        0.0,
        90.0,
        180.0,
        270.0,
    ]
    assert [record.wind_speed for record in forecast.records] == [1.0] * 4


@pytest.mark.parametrize(
    ("wind_u", "wind_v", "speed", "bearing"),
    [
        (3.0, 4.0, 5.0, 216.86989764584402),
        (-2.0, -2.0, 2.8284271247461903, 45.0),
        (2.0, -2.0, 2.8284271247461903, 315.0),
        (-0.0, -1.0, 1.0, 0.0),
        (1e-17, -1.0, 1.0, 0.0),
    ],
)
def test_wind_speed_and_bearing(wind_u, wind_v, speed, bearing) -> None:
    """Test wind speed and meteorological bearing from the components."""
    record = make_record(wind_u=wind_u, wind_v=wind_v)

    assert record.wind_speed == pytest.approx(speed)
    assert record.wind_bearing == pytest.approx(bearing)
    assert 0.0 <= record.wind_bearing < 360.0


@pytest.mark.parametrize(("wind_u", "wind_v"), [(None, 1.0), (1.0, None), (None, None)])
def test_wind_with_missing_component(wind_u, wind_v) -> None:
    """Test a missing component makes wind speed and bearing unknown."""
    record = make_record(wind_u=wind_u, wind_v=wind_v)

    assert record.wind_speed is None
    assert record.wind_bearing is None


def test_calm_wind_has_no_bearing() -> None:
    """Test calm air has a speed of zero and no bearing."""
    record = make_record(wind_u=0.0, wind_v=-0.0)

    assert record.wind_speed == 0.0
    assert record.wind_bearing is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "expected_index"),
    [
        ("2026-09-26T03:59:59+00:00", None),
        ("2026-09-26T04:00+00:00", 0),
        ("2026-09-26T05:30+00:00", 1),
        ("2026-09-26T07:30+02:00", 1),
        ("2026-09-26T06:59:59+00:00", 2),
        ("2026-09-26T07:59:59+00:00", 3),
        ("2026-09-26T08:00+00:00", None),
    ],
)
async def test_current_record(aresponses, nwp_payload, now, expected_index) -> None:
    """Test the record for the hour in progress is returned."""
    add_forecast_response(aresponses, nwp_payload)

    async with NwpClient() as client:
        forecast = await client.get_forecast(latitude=47.5, longitude=14.0)

    record = forecast.current_record(datetime.fromisoformat(now))
    if expected_index is None:
        assert record is None
    else:
        assert record is forecast.records[expected_index]


def test_current_record_defaults_to_now() -> None:
    """Test the current time is used when none is given."""
    valid_time = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
    records = tuple(
        make_record(valid_time=valid_time + timedelta(hours=offset))
        for offset in (-1, 0, 1)
    )
    forecast = NwpForecast(
        reference_time=valid_time,
        requested_latitude=47.5,
        requested_longitude=14.0,
        resolved_latitude=47.5,
        resolved_longitude=14.0,
        records=records,
    )

    assert forecast.current_record() is records[1]


def test_current_record_requires_aware_time() -> None:
    """Test a naive time is rejected instead of compared."""
    forecast = NwpForecast(
        reference_time=datetime.fromisoformat("2026-09-26T00:00+00:00"),
        requested_latitude=47.5,
        requested_longitude=14.0,
        resolved_latitude=47.5,
        resolved_longitude=14.0,
        records=(make_record(),),
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        forecast.current_record(datetime(2026, 9, 26, 4, 30))


def make_forecast(*radiations: float | None) -> NwpForecast:
    """Return a forecast with hourly records and the given global radiation."""
    start = datetime.fromisoformat("2026-12-16T05:00+00:00")
    return NwpForecast(
        reference_time=start,
        requested_latitude=47.0,
        requested_longitude=15.4,
        resolved_latitude=47.0,
        resolved_longitude=15.4,
        records=tuple(
            make_record(
                valid_time=start + timedelta(hours=index),
                surface_global_radiation=radiation,
            )
            for index, radiation in enumerate(radiations)
        ),
    )


def test_is_daytime_uses_the_next_record() -> None:
    """Test the hour is described by the radiation of the record after it."""
    # Values of a real forecast for Graz around sunrise: the sun rises at
    # about 06:45 UTC, so the hour from 06:00 already has radiation.
    forecast = make_forecast(0.0, 0.0, 1.9, 51.9)

    assert [forecast.is_daytime(record) for record in forecast.records] == [
        False,
        True,
        True,
        None,
    ]


def test_is_daytime_after_sunset() -> None:
    """Test the hour after sunset is night although its record has radiation."""
    # Around sunset at about 15:05 UTC: the 16:00 record still averages the
    # last minutes of sunshine between 15:00 and 16:00.
    forecast = make_forecast(148.8, 51.4, 0.1, 0.0)

    assert [forecast.is_daytime(record) for record in forecast.records] == [
        True,
        True,
        False,
        None,
    ]


def test_is_daytime_missing_radiation() -> None:
    """Test missing radiation makes day or night unknown."""
    forecast = make_forecast(0.0, None)

    assert forecast.is_daytime(forecast.records[0]) is None


def test_is_daytime_needs_the_following_hour() -> None:
    """Test a gap in the records makes day or night unknown."""
    forecast = make_forecast(0.0, 50.0)
    gap = NwpForecast(
        reference_time=forecast.reference_time,
        requested_latitude=forecast.requested_latitude,
        requested_longitude=forecast.requested_longitude,
        resolved_latitude=forecast.resolved_latitude,
        resolved_longitude=forecast.resolved_longitude,
        records=(
            forecast.records[0],
            make_record(
                valid_time=forecast.records[0].valid_time + timedelta(hours=2),
                surface_global_radiation=50.0,
            ),
        ),
    )

    assert gap.is_daytime(gap.records[0]) is None
