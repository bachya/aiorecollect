"""Define an client to interact with ReCollect Waste."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout
from aiohttp.client_exceptions import ClientError

from aiorecollect.errors import DataError, RequestError

_LOGGER = logging.getLogger(__name__)

ADDRESS_URL = "https://api.recollect.net/api/areas/{}/services/{}/address-suggest"
API_URL_SCAFFOLD = "https://api.recollect.net/api/places/{0}/services/{1}/events"

DEFAULT_TIMEOUT = 10


@dataclass(frozen=True)
class PickupType:
    """Define a waste pickup type."""

    name: str
    friendly_name: str | None = None


@dataclass(frozen=True)
class PickupEvent:
    """Define a waste pickup event."""

    date: date
    pickup_types: list[PickupType]
    area_name: str | None


@dataclass(frozen=True)
class Address:
    """Define a selectable address and the IDs needed to fetch its schedule."""

    name: str
    place_id: str
    service_id: int


async def _async_get_json(
    url: str, params: dict[str, str], session: ClientSession | None
) -> object:
    """Fetch JSON, closing only sessions created here."""
    owns_session = False
    if session is None or session.closed:
        session = ClientSession(timeout=ClientTimeout(total=DEFAULT_TIMEOUT))
        owns_session = True

    try:
        async with session.get(url, params=params) as resp:
            resp.raise_for_status()
            return await resp.json()
    except (ClientError, asyncio.TimeoutError) as err:
        raise RequestError(err) from None
    except ValueError as err:
        raise DataError("Invalid JSON response") from err
    finally:
        if owns_session:
            await session.close()


async def async_search_addresses(
    area: str,
    query: str,
    *,
    service_id: int | None = None,
    locale: str = "en",
    session: ClientSession | None = None,
) -> list[Address]:
    """Search for addresses before creating a Client.

    Args:
        area: ReCollect area name, such as GuelphON.
        query: Street address or partial address.
        service_id: Optional service ID. Defaults to the area's waste service.
        locale: ReCollect locale for the results.
        session: An optional aiohttp ClientSession.

    Returns:
        Selectable addresses in the order returned by ReCollect.

    Raises:
        RequestError: Raised upon an underlying HTTP error.
        DataError: Raised if the response is not a JSON list.
    """
    service = service_id if service_id is not None else "waste"
    url = ADDRESS_URL.format(quote(area, safe=""), service)
    try:
        data = await _async_get_json(url, {"q": query, "locale": locale}, session)
    except RequestError:
        # The request URL can contain a street address.
        raise RequestError("Address search failed") from None
    if not isinstance(data, list):
        raise DataError("Expected a list of address suggestions")

    addresses = []
    for item in data:
        if not isinstance(item, dict) or item.get("type") != "parcel":
            continue
        name = item.get("name")
        place_id = item.get("place_id")
        result_service = item.get("service_id")
        if not isinstance(result_service, int) or isinstance(result_service, bool):
            continue
        if isinstance(name, str) and name and isinstance(place_id, str) and place_id:
            addresses.append(Address(name, place_id, result_service))
    return addresses


class Client:
    """Define a client."""

    def __init__(
        self, place_id: str, service_id: int, *, session: ClientSession | None = None
    ) -> None:
        """Initialize.

        Args:
            place_id: A ReCollect Waste place ID.
            service_id: A ReCollect Waste service ID.
            session: An optional aiohttp ClientSession.
        """
        self._api_url = API_URL_SCAFFOLD.format(place_id, service_id)
        self._session = session
        self.place_id = place_id
        self.service_id = service_id

    async def _async_get_pickup_data(
        self, *, start_date: date | None = None, end_date: date | None = None
    ) -> dict[str, Any]:
        """Get pickup data (with an optional start and/or end date).

        Args:
            start_date: An optional start date to filter results with.
            end_date: An optional end date to filter results with.

        Returns:
            An API response payload.
        """
        url = self._api_url
        if start_date and end_date:
            url += f"?after={start_date.isoformat()}&before={end_date.isoformat()}"

        # Hide reminders unrelated to actual pickups.
        data = await _async_get_json(url, {"hide": "reminder_only"}, self._session)
        _LOGGER.debug("Data received for %s: %s", url, data)

        return cast(dict[str, Any], data)

    async def async_get_next_pickup_event(self) -> PickupEvent:
        """Get the very next pickup event.

        Returns:
            A PickupEvent object.

        Raises:
            DataError: Raised on invalid data.
        """
        pickup_events = await self.async_get_pickup_events()
        for event in pickup_events:
            if event.date >= date.today():
                return event
        raise DataError("No pickup events found after today")

    async def async_get_pickup_events(
        self, *, start_date: date | None = None, end_date: date | None = None
    ) -> list[PickupEvent]:
        """Get pickup events.

        Args:
            start_date: An optional start date to filter results with.
            end_date: An optional end date to filter results with.

        Returns:
            A list of PickupEvent objects.
        """
        pickup_data = await self._async_get_pickup_data(
            start_date=start_date, end_date=end_date
        )
        area_name = None

        events = []
        for event in pickup_data["events"]:
            if "flags" not in event:
                continue

            pickup_types = []
            for flag in event["flags"]:
                if flag.get("event_type") != "pickup":
                    continue

                # The area name sometimes only exists at the flag level, so as soon as
                # we find it within valid, "pickup"-type flags, we save it:
                if not area_name:
                    area_name = flag["area_name"]

                pickup_types.append(PickupType(flag["name"], flag.get("subject")))

            # If this event doesn't include any "pickup" flags, don't bother including
            # it (since, in that case, it really isn't an event we care about):
            if not pickup_types:
                continue

            events.append(
                PickupEvent(
                    datetime.strptime(event["day"], "%Y-%m-%d").date(),
                    pickup_types,
                    area_name,
                )
            )

        return events
