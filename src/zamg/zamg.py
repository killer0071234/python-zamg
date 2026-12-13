"""GeoSphere Austria Weather Data Client."""  # fmt: skip
from __future__ import annotations

import asyncio
import json
import zoneinfo
from datetime import datetime, timedelta
from sys import version_info

import aiohttp
from aiohttp.hdrs import USER_AGENT

from . import __version__
from .exceptions import (
    ZamgApiError,
    ZamgNoDataError,
    ZamgStationNotFoundError,
    ZamgStationUnknownError,
)
from .nwp import NwpClient, NwpForecast
from .symbols import symbol_to_condition, symbol_to_text

if version_info >= (3, 11):
    from asyncio import timeout
else:
    from async_timeout import timeout

CLIENT_AGENT = f"Python/{version_info[0]}.{version_info[1]} +https://github.com/killer0071234/python-zamg python-zamg/{__version__}"
DEFAULT_FORECAST_PARAMETERS = "t2m,rr_acc,u10m,v10m,tcc,sy,rh2m"
CURRENT_FORECAST_PARAMETERS = ("t2m", "rh2m", "u10m", "v10m", "tcc", "sy", "rr_acc")
"""Parameters get_forecast_current() returns by default, if available."""
LEGACY_FORECAST_PARAMETERS = {
    "cape": (
        "convective_available_potential_energy",
        "Convective available potential energy",
        "m2 s-2",
    ),
    "rain_acc": ("rainfall", "total rainfall amount", "kg m-2"),
    "rh2m": ("relative_humidity", "relative humidity 2m above ground", "%"),
    "rr_acc": ("precipitation", "total precipitation amount", "kg m-2"),
    "snow_acc": ("snowfall", "total snowfall amount", "kg m-2"),
    "snowlmt": ("snow_limit", "snowlimit", "m"),
    "sundur_acc": ("sunshine_duration", "sunshine duration accumulated", "s"),
    "sy": ("symbol", "weather symbol", "1"),
    "t2m": ("temperature", "2m temperature", "degree Celsius"),
    "tcc": ("cloud_cover", "Total cloud cover", "1"),
    "u10m": ("wind_u", "10m wind speed in eastward direction", "m s-1"),
    "v10m": ("wind_v", "10m wind speed in northward direction", "m s-1"),
}
"""NWP v1 parameter name -> (NwpForecastRecord field, v1 name, v1 unit)."""


class ZamgData:
    """The class for handling the data retrieval."""

    dataset_metadata_url: str = (
        "https://dataset.api.hub.geosphere.at/v1/station/current/tawes-v1-10min/metadata"
    )
    """API url to fetch possible stations and parameters."""
    dataset_data_url: str = (
        "https://dataset.api.hub.geosphere.at/v1/station/current/tawes-v1-10min?parameters="
    )
    """API url to fetch current conditions of a weather station."""
    forecast_metadata_url: str = (
        "https://dataset.api.hub.geosphere.at/v1/grid/forecast/nwp-v1-1h-2500m/metadata"
    )
    """API url to fetch possible stations and parameters."""
    request_timeout: float = 8.0
    headers = {
        USER_AGENT: CLIENT_AGENT,
    }
    session: aiohttp.client.ClientSession | None = None
    _close_session: bool = False
    verify_ssl: bool | None = None
    """Set to False to ignore SSL errors."""
    station_parameters: str | None = None
    forecast_parameters: str | None = None
    """Comma separated list of station parameter to get from GeoSphere Austria."""
    _timestamp: str | None = None
    _timestamp_forecast: str | None = None
    _station_id: str = ""
    _all_station_parameters: str | None = None
    """Comma separated list of all possible station parameters."""
    _all_forecast_parameters: str | None = None
    """Comma separated list of all possible forecast parameters."""
    _stations: tuple | None = None
    _forecast_cache_key: tuple[str, str] | None = None
    """(lat_lon, forecast parameters) of the cached forecast."""

    def __init__(
        self,
        default_station_id: str = "",
        session: aiohttp.client.ClientSession | None = None,
    ):
        """Initialize the api client."""
        self.data = {}
        self.data_forecast = {}
        self._station_id = default_station_id
        self.session = session

    def get_forecast_current(
        self,
        forecast_data: dict | None = None,
        parameters: tuple[str, ...] | None = None,
    ) -> dict:
        """Return selected forecast parameters for the current/next timestamp.

        If there is no timestamp equal to "now", the next available one is used.
        Without parameters, those of CURRENT_FORECAST_PARAMETERS that the
        forecast contains are returned. Hourly rain and wind speed are only
        derived when their source parameters are in the forecast.
        """
        try:
            data = forecast_data if forecast_data is not None else self.data_forecast
            timestamps = data["timestamps"]
            parsed_timestamps = [
                datetime.strptime(timestamp, "%Y-%m-%dT%H:%M%z")
                for timestamp in timestamps
            ]

            now_utc = datetime.now(zoneinfo.ZoneInfo("UTC")).replace(
                second=0, microsecond=0
            )
            index = next(
                (
                    idx
                    for idx, timestamp in enumerate(parsed_timestamps)
                    if timestamp >= now_utc
                ),
                len(parsed_timestamps) - 1,
            )

            forecast_parameters = data["features"][0]["properties"]["parameters"]

            result = {
                "reference_time": data.get("reference_time"),
                "timestamp": timestamps[index],
            }
            if parameters is None:
                parameters = tuple(
                    parameter
                    for parameter in CURRENT_FORECAST_PARAMETERS
                    if parameter in forecast_parameters
                )
            for parameter in parameters:
                result[parameter] = forecast_parameters[parameter]["data"][index]

            if "rr_acc" in forecast_parameters:
                rr_acc_data = forecast_parameters["rr_acc"]["data"]
                rr_acc_prev = rr_acc_data[max(index - 1, 0)]
                result["rr_acc_prev"] = rr_acc_prev
                result["rain"] = _hourly_rain(rr_acc_data[index], rr_acc_prev)
            if "u10m" in forecast_parameters and "v10m" in forecast_parameters:
                result["wind_speed"] = _wind_speed(
                    forecast_parameters["u10m"]["data"][index],
                    forecast_parameters["v10m"]["data"][index],
                )
            # Translate the weather symbol into a description and condition.
            if "sy" in forecast_parameters:
                symbol = forecast_parameters["sy"]["data"][index]
                result["sy_text"] = symbol_to_text(symbol)
                result["condition"] = symbol_to_condition(symbol)

            return result
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise ZamgNoDataError(exc) from exc

    def _get_forecast_from_now(self, forecast_data: dict | None = None) -> dict:
        """Return forecast payload trimmed to timestamps from now onward."""
        try:
            data = forecast_data if forecast_data is not None else self.data_forecast
            timestamps = data["timestamps"]
            parsed_timestamps = [
                datetime.strptime(timestamp, "%Y-%m-%dT%H:%M%z")
                for timestamp in timestamps
            ]

            now_utc = datetime.now(zoneinfo.ZoneInfo("UTC")).replace(
                second=0, microsecond=0
            )
            index = next(
                (
                    idx
                    for idx, timestamp in enumerate(parsed_timestamps)
                    if timestamp >= now_utc
                ),
                len(parsed_timestamps) - 1,
            )

            trimmed_data = dict(data)
            trimmed_data["timestamps"] = timestamps[index:]

            trimmed_features = []
            for feature in data["features"]:
                trimmed_feature = dict(feature)
                properties = dict(feature["properties"])
                parameters = properties["parameters"]
                trimmed_parameters = {}

                for parameter_name, parameter_values in parameters.items():
                    trimmed_parameter_values = dict(parameter_values)
                    trimmed_parameter_values["data"] = parameter_values["data"][index:]
                    trimmed_parameters[parameter_name] = trimmed_parameter_values

                # Derive rain and wind_speed for each remaining forecast step.
                if "rr_acc" in parameters:
                    rr_acc_data = parameters["rr_acc"]["data"]
                    trimmed_parameters["rain"] = {
                        "name": "hourly rain",
                        "unit": "kg m-2",
                        "data": [
                            _hourly_rain(rr_acc_data[idx], rr_acc_data[max(idx - 1, 0)])
                            for idx in range(index, len(rr_acc_data))
                        ],
                    }

                if "u10m" in parameters and "v10m" in parameters:
                    u10m_data = parameters["u10m"]["data"]
                    v10m_data = parameters["v10m"]["data"]
                    trimmed_parameters["wind_speed"] = {
                        "name": "10m wind speed",
                        "unit": "km h-1",
                        "data": [
                            _wind_speed(u10m_data[idx], v10m_data[idx])
                            for idx in range(index, len(u10m_data))
                        ],
                    }

                # Translate the weather symbol into descriptions and conditions.
                if "sy" in parameters:
                    sy_data = parameters["sy"]["data"][index:]
                    trimmed_parameters["sy_text"] = {
                        "name": "weather symbol text",
                        "unit": None,
                        "data": [symbol_to_text(symbol) for symbol in sy_data],
                    }
                    trimmed_parameters["condition"] = {
                        "name": "weather condition",
                        "unit": None,
                        "data": [symbol_to_condition(symbol) for symbol in sy_data],
                    }

                properties["parameters"] = trimmed_parameters
                trimmed_feature["properties"] = properties
                trimmed_features.append(trimmed_feature)

            trimmed_data["features"] = trimmed_features
            return trimmed_data
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise ZamgNoDataError(exc) from exc

    async def zamg_stations(self) -> dict[str:(float, float, str)]:
        """Return {station_id: (lat, lon, name)} for all public data stations.
        In addition we also get all possible readable parameters for a station."""

        def _to_float(val: str) -> str | float:
            try:
                return float(val.replace(",", "."))
            except ValueError:
                return val

        if self._stations is not None:
            return self._stations

        try:
            if self.session is None:
                self.session = aiohttp.client.ClientSession()
                self._close_session = True

            async with timeout(self.request_timeout):
                response = await self.session.get(
                    url=self.forecast_metadata_url,
                    allow_redirects=True,
                    headers=self.headers,
                    verify_ssl=self.verify_ssl,
                )
            if response.status in (200, 301):
                contents = await response.read()
                response.close()
                self._forecast_metadata = json.loads(contents)
                # extract all possible parameters
                parameter_list = json.loads(contents)["parameters"]
                station_parameters = ""
                for parameter in parameter_list:
                    station_parameters += parameter["name"] + ","
                station_parameters = station_parameters.rstrip(station_parameters[-1])
                self._all_forecast_parameters = station_parameters
                # also set default station parameter to read
                if self.forecast_parameters is None:
                    self.forecast_parameters = station_parameters

            async with timeout(self.request_timeout):
                response = await self.session.get(
                    url=self.dataset_metadata_url,
                    allow_redirects=True,
                    headers=self.headers,
                    verify_ssl=self.verify_ssl,
                )
            if response.status in (200, 301):
                contents = await response.read()
                response.close()
                # extract all possible parameters
                parameter_list = json.loads(contents)["parameters"]
                station_parameters = ""
                for parameter in parameter_list:
                    station_parameters += parameter["name"] + ","
                station_parameters = station_parameters.rstrip(station_parameters[-1])
                self._all_station_parameters = station_parameters
                # also set default station parameter to read
                if self.station_parameters is None:
                    self.station_parameters = station_parameters
                # extract all stations out of parameters
                station_list = json.loads(contents)["stations"]
                stations = {}
                for station in station_list:
                    stations[station["id"]] = tuple(
                        _to_float(str(station[coord]))
                        for coord in ("lat", "lon", "name")
                    )
                self._stations = stations
                return stations

        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ZamgApiError(exc) from exc
        except ValueError as exc:
            raise ZamgNoDataError(exc) from exc

    @property
    def forecast_metadata(self) -> dict | None:
        return getattr(self, "_forecast_metadata", None)

    async def closest_station(self, lat: float, lon: float) -> str:
        """Return the station_id of the closest station to our lat/lon."""

        try:
            stations = await self.zamg_stations()

            def _comparable_dist(zamg_id):
                """Calculate the pseudo-distance from lat/lon."""
                station_lat, station_lon, _ = stations[zamg_id]
                return (lat - station_lat) ** 2 + (lon - station_lon) ** 2

            self._station_id = min(stations, key=_comparable_dist)
            return self._station_id
        except (KeyError, TypeError, ValueError) as exc:
            raise ZamgStationNotFoundError(exc) from exc

    def get_data(self, parameter: str, data_type: str = "data") -> str | None:
        """Get a specific data entry.
        To get possible parameters use get_all_parameters()
        Possible data_types:
        - data: default, data value of parameter
        - name: name of parameter
        - unit: data value unit of parameter"""
        try:
            return self.data[self._station_id][parameter][data_type]
        except KeyError as exc:
            raise ZamgNoDataError(exc) from exc

    def get_all_parameters(self) -> list[str]:
        """Get a list of all possible Parameters which can be read from GeoSphere Austria."""
        if self._all_station_parameters is None:
            return {}
        return self._all_station_parameters.split(",")

    def get_parameters(self) -> list[str]:
        """Get a list of parameters which are read from GeoSphere Austria.
        The returned list are possible data_type parameter for function get_data()"""
        if self.station_parameters is None:
            return {}
        return self.station_parameters.split(",")

    def set_parameters(self, param: list[str]) -> None:
        """Set the list of parameters to read with uodate() function from GeoSphere Austria."""
        self.station_parameters = ",".join(param)

    def get_forecast_all_parameters(self) -> list[str]:
        """Get a list of all possible Parameters which can be read from GeoSphere Austria."""
        if self._all_forecast_parameters is None:
            return {}
        return self._all_forecast_parameters.split(",")

    def get_forecast_parameters(self) -> list[str]:
        """Get a list of parameters which are read from GeoSphere Austria.
        The returned list are possible data_type parameter for function get_data()"""
        if self.forecast_parameters is None:
            return {}
        return self.forecast_parameters.split(",")

    def set_forecast_parameters(self, param: list[str]) -> None:
        """Set the list of parameters to read with uodate() function from GeoSphere Austria."""
        self.forecast_parameters = ",".join(param)

    @property
    def get_station_name(self) -> str:
        """Return the current Station name."""
        try:
            _, _, name = self._stations[self._station_id]
            return name
        except (KeyError, TypeError) as exc:
            raise ZamgStationUnknownError(exc) from exc

    @property
    def get_station_location(self) -> tuple[float, float]:
        """Return the current Station location as (lat, lon)."""
        try:
            lat, lon, _ = self._stations[self._station_id]
            return (lat, lon)
        except (KeyError, TypeError) as exc:
            raise ZamgStationUnknownError(exc) from exc

    def set_default_station(self, station_id: str):
        """Set the default station_id for update()."""
        self._station_id = station_id

    @property
    def last_update(self) -> datetime | None:
        """Return the timestamp of the most recent data."""
        if self._timestamp is not None:
            return datetime.strptime(self._timestamp, "%Y-%m-%dT%H:%M%z")
        return None

    @property
    def last_forecast_update(self) -> datetime | None:
        """Return the timestamp of the most recent data."""
        if self._timestamp_forecast is not None:
            return datetime.strptime(self._timestamp_forecast, "%Y-%m-%dT%H:%M%z")
        return None

    async def update(self) -> dict | None:
        """Return a list of all current observations of the default station id."""
        if self._station_id == "":
            return None
        if self.last_update and (
            self.last_update + timedelta(minutes=5)
            > datetime.now(zoneinfo.ZoneInfo("UTC"))
        ):
            return (
                self.data
            )  # Not time to update yet; we are just reading every 5 minutes
        try:
            # initialize station parameters
            if self.station_parameters is None:
                await self.zamg_stations()
            if self.station_parameters is None:
                raise ZamgApiError(
                    "Failed to initialize station parameters from metadata"
                )

            if self.session is None:
                self.session = aiohttp.client.ClientSession()
                self._close_session = True

            async with timeout(self.request_timeout):
                response = await self.session.get(
                    url=self.dataset_data_url
                    + str(self.station_parameters)
                    + "&station_ids="
                    + str(self._station_id),
                    allow_redirects=True,
                    headers=self.headers,
                    verify_ssl=self.verify_ssl,
                )
            if response.status in (200, 301):
                contents = await response.read()
                response.close()

                observations = json.loads(contents)["features"][0]["properties"][
                    "parameters"
                ]

                self._timestamp = json.loads(contents)["timestamps"][0]

                self.data[self._station_id] = dict(observations)

                for observation in observations:
                    # hack to put data into one single slot, maybe there are easier solutions, but hey it works ;-)
                    self.data[self._station_id][observation]["data"] = self.data[
                        self._station_id
                    ][observation]["data"][0]

                return self.data
            raise ZamgApiError(f"Got status {response.status} from GeoSphere Austria")
        except (aiohttp.ClientError, asyncio.TimeoutError, ZamgApiError) as exc:
            raise ZamgApiError(exc) from exc
        except (TypeError, ValueError, KeyError) as exc:
            raise ZamgNoDataError(exc) from exc

    async def get_forecast(
        self, lat_lon: str | None = None, current_only: bool = False
    ) -> dict | None:
        """Return the forecast for a location in the legacy NWP v1 format.

        GeoSphere Austria discontinued NWP v1, so the data is read from NWP v2
        with NwpClient and converted to the v1 parameter names, units, and
        dictionary shape. New code should use NwpClient directly.

        A forecast is reused for 5 minutes for the same location and
        forecast parameters.
        """
        if lat_lon is None:
            station_lat, station_lon = self.get_station_location
            lat_lon = f"{station_lat},{station_lon}"
        parameters = self.forecast_parameters or DEFAULT_FORECAST_PARAMETERS
        cache_key = (lat_lon, parameters)

        if (
            self.last_forecast_update
            and self._forecast_cache_key == cache_key
            and self.last_forecast_update + timedelta(minutes=5)
            > datetime.now(zoneinfo.ZoneInfo("UTC"))
        ):
            if current_only:
                return self.get_forecast_current()
            return self._get_forecast_from_now()

        if self.session is None:
            self.session = aiohttp.client.ClientSession()
            self._close_session = True
        client = NwpClient(session=self.session)
        client.headers = self.headers
        client.request_timeout = self.request_timeout
        client.verify_ssl = self.verify_ssl
        try:
            latitude, longitude = (float(value) for value in lat_lon.split(","))
            forecast = await client.get_forecast(latitude=latitude, longitude=longitude)
        except ValueError as exc:
            raise ZamgApiError(exc) from exc

        self.data_forecast = _legacy_forecast_data(forecast, parameters.split(","))
        self._timestamp_forecast = (
            datetime.now(zoneinfo.ZoneInfo("UTC"))
            .replace(second=0, microsecond=0)
            .strftime("%Y-%m-%dT%H:%M%z")
        )
        self._forecast_cache_key = cache_key
        if current_only:
            return self.get_forecast_current()
        return self._get_forecast_from_now()

    async def __aenter__(self) -> ZamgData:
        """Async enter.

        Returns:
            The GeoSphere Austria object.
        """
        return self

    async def __aexit__(self, *_exc_info) -> None:
        """Async exit.

        Args:
            _exc_info: Exec type.
        """
        if self.session is not None and self._close_session:
            await self.session.close()
            self.session = None


def _legacy_forecast_data(forecast: NwpForecast, parameters: list[str]) -> dict:
    """Convert an NWP v2 forecast to the NWP v1 response shape.

    Parameters without an NWP v2 equivalent are left out.
    """
    legacy_parameters = {}
    for name in parameters:
        if name not in LEGACY_FORECAST_PARAMETERS:
            continue
        field, long_name, unit = LEGACY_FORECAST_PARAMETERS[name]
        data = [getattr(record, field) for record in forecast.records]
        if name == "tcc":
            # NWP v2 reports cloud cover in percent, NWP v1 as a fraction.
            data = [None if value is None else value / 100 for value in data]
        elif name.endswith("_acc"):
            data = _accumulate(data)
        legacy_parameters[name] = {"name": long_name, "unit": unit, "data": data}

    timestamps = [
        record.valid_time.isoformat(timespec="minutes") for record in forecast.records
    ]
    return {
        "media_type": "application/json",
        "type": "FeatureCollection",
        "version": "v1",
        "reference_time": forecast.reference_time.isoformat(timespec="minutes"),
        "timestamps": timestamps,
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [
                        forecast.resolved_longitude,
                        forecast.resolved_latitude,
                    ],
                },
                "properties": {"parameters": legacy_parameters},
            }
        ],
        "datapoints": len(legacy_parameters) * len(timestamps),
    }


def _hourly_rain(rr_acc: float | None, rr_acc_prev: float | None) -> float | None:
    """Return the rain of one step from two accumulated values, or None."""
    if rr_acc is None or rr_acc_prev is None:
        return None
    rain = round(rr_acc - rr_acc_prev, 3)
    return rain if rain >= 0 else rr_acc


def _wind_speed(u10m: float | None, v10m: float | None) -> float | None:
    """Return the wind speed in km/h from its m/s components, or None."""
    if u10m is None or v10m is None:
        return None
    return round((u10m**2 + v10m**2) ** 0.5 * 3.6, 1)


def _accumulate(values: list[float | None]) -> list[float | None]:
    """Sum up NWP v2 interval values like the accumulated NWP v1 parameters.

    The sum starts at the first returned step instead of the model run. A
    missing value makes this and all later sums unknown. Rounding removes
    float noise; the API reports at most three decimals.
    """
    sums: list[float | None] = []
    total: float | None = 0.0
    for value in values:
        total = None if total is None or value is None else round(total + value, 3)
        sums.append(total)
    return sums
