# pylint: disable=W0621
"""Asynchronous Python client for GeoSphere Austria forecast weather data."""

import asyncio

from src.zamg.exceptions import ZamgError
from src.zamg.nwp import NwpClient
from src.zamg.symbols import symbol_to_text


async def main():
    """Sample of getting NWP forecast data."""
    try:
        async with NwpClient() as client:
            # option to disable verify of ssl check
            client.verify_ssl = False
            # get the hourly forecast for the model grid point closest to the coordinates
            forecast = await client.get_forecast(latitude=46.99, longitude=15.499)

        print(f"reference_time: {forecast.reference_time}")
        print(
            f"resolved grid point: {forecast.resolved_latitude}, "
            f"{forecast.resolved_longitude}"
        )

        # record for the hour in progress
        record = forecast.current_record()
        if record is not None:
            print(
                f"current_record: {record.valid_time} "
                f"temperature={record.temperature} "
                f"wind_speed={record.wind_speed} "
                f"wind_bearing={record.wind_bearing} "
                f"symbol={symbol_to_text(record.symbol)}"
            )

        # all hourly records
        for record in forecast.records:
            print(
                f"{record.valid_time}: "
                f"temperature={record.temperature} "
                f"precipitation={record.precipitation} "
                f"symbol={symbol_to_text(record.symbol)}"
            )

    except (ZamgError, ValueError) as exc:
        print(exc)


if __name__ == "__main__":
    asyncio.run(main())
