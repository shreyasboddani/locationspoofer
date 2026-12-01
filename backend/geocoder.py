"""Explicit submitted searches with a shared rate limit and result cache."""

import asyncio
import os
import time
from collections import OrderedDict

import httpx
from pydantic import ValidationError

from backend.models import Coordinate, SearchResult

USER_AGENT = "GeoSimMac/1.0 (+https://github.com/shreyasboddani/locationspoofer)"


class GeocodingError(RuntimeError):
    pass


class Geocoder:
    def __init__(self, client: httpx.AsyncClient, interval: float = 1.0):
        self.client = client
        self.interval = interval
        self.url = os.getenv("GEOSIM_NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
        self.lock = asyncio.Lock()
        self.next_request = 0.0
        self.cache: OrderedDict[str, list[SearchResult]] = OrderedDict()

    async def search(self, query: str) -> list[SearchResult]:
        query = " ".join(query.split())
        if len(query) < 3:
            return []
        key = query.casefold()
        async with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            await asyncio.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.interval
            try:
                response = await self.client.get(
                    self.url, params={"q": query, "format": "jsonv2", "limit": 6},
                    headers={"User-Agent": USER_AGENT},
                )
                response.raise_for_status()
                rows = response.json()
                if not isinstance(rows, list):
                    raise ValueError("Unexpected response")
                results = [
                    SearchResult(
                        label=row["display_name"],
                        coordinate=Coordinate(lat=row["lat"], lon=row["lon"]),
                    )
                    for row in rows
                ]
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ValidationError) as exc:
                raise GeocodingError("Place search is unavailable. Try again or pick a point on the map.") from exc
            self.cache[key] = results
            if len(self.cache) > 128:
                self.cache.popitem(last=False)
            return results


class PlaceSuggestions:
    """Map-biased Photon results for interactive search."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.url = os.getenv("GEOSIM_PHOTON_URL", "https://photon.komoot.io/api/")
        self.lock = asyncio.Lock()
        self.next_request = 0.0
        self.cache: OrderedDict[tuple[str, float, float], list[SearchResult]] = OrderedDict()

    @staticmethod
    def _result(feature: dict) -> SearchResult | None:
        props = feature["properties"]
        address = " ".join(str(props[key]) for key in ("housenumber", "street") if props.get(key))
        title = props.get("name") or address or props.get("city") or props.get("locality")
        if not title:
            return None
        parts = dict.fromkeys(
            part for part in (address, props.get("city"), props.get("state"), props.get("country"))
            if part and part != title
        )
        place = feature["geometry"]["coordinates"]
        return SearchResult(
            label=", ".join((title, *parts)), title=title, subtitle=", ".join(parts),
            coordinate=Coordinate(lat=place[1], lon=place[0]), kind=props.get("osm_value"),
        )

    async def search(self, query: str, bias: Coordinate) -> list[SearchResult]:
        query = " ".join(query.split())
        if len(query) < 3:
            return []
        key = (query.casefold(), round(bias.lat, 1), round(bias.lon, 1))
        async with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            await asyncio.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + 0.8
            try:
                response = await self.client.get(
                    self.url,
                    params={"q": query, "lat": bias.lat, "lon": bias.lon, "limit": 6},
                    headers={"User-Agent": USER_AGENT}, timeout=3.5,
                )
                response.raise_for_status()
                features = response.json()["features"]
                results: list[SearchResult] = []
                seen: set[str] = set()
                for feature in features:
                    result = self._result(feature)
                    if result and result.label not in seen:
                        seen.add(result.label)
                        results.append(result)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                raise GeocodingError("Live place suggestions are unavailable. Press Return to search.") from exc
            self.cache[key] = results
            if len(self.cache) > 100:
                self.cache.popitem(last=False)
            return results
