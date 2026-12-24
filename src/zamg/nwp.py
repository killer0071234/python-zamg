"""GeoSphere Austria numerical weather prediction client."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ._dataset import DatasetClient, parse_forecast, validate_coordinate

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


class NwpClient(DatasetClient):
    """Asynchronous client for GeoSphere Austria NWP v2 forecasts."""

    async def get_forecast(self, *, latitude: float, longitude: float) -> NwpForecast:
        """Return an hourly forecast for the nearest model grid point."""
        requested_latitude = validate_coordinate(latitude, "latitude", -90.0, 90.0)
        requested_longitude = validate_coordinate(longitude, "longitude", -180.0, 180.0)
        payload = await self._get_json(
            FORECAST_URL,
            {
                "parameters": ",".join(FORECAST_PARAMETERS),
                "lat_lon": f"{requested_latitude},{requested_longitude}",
            },
        )
        forecast = parse_forecast(payload, EXPECTED_UNITS)
        return NwpForecast(
            reference_time=forecast.reference_time,
            requested_latitude=requested_latitude,
            requested_longitude=requested_longitude,
            resolved_latitude=forecast.resolved_latitude,
            resolved_longitude=forecast.resolved_longitude,
            records=_build_records(forecast.valid_times, forecast.parameter_values),
        )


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
