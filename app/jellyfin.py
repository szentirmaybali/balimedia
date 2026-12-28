"""Jellyfin: the "Lejátszás" button on the detail page of a title that is on disk. It finds the title's item in
Jellyfin by its IMDb / TMDB / TVDB id (never by the name alone) and links to the item's page in Jellyfin's web
app, where its own Play button starts it."""
import logging

import httpx

from .arr import MOVIE

log = logging.getLogger("balimedia.jellyfin")


class Jellyfin:
    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None, timeout: float = 10):
        self.url = url.rstrip("/")
        self.http = httpx.Client(base_url=self.url, timeout=timeout, transport=transport,
                                 headers={"Authorization": f'MediaBrowser Token="{key}"'})

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params)
        r.raise_for_status()
        return r.json()

    def server_id(self) -> str:
        return self._get("/System/Info/Public").get("Id") or ""

    def find(self, kind: str, name: str, ids: dict) -> str | None:
        """The item id of the movie / series whose provider ids match one of `ids` ({"imdb": "tt…", "tmdb": 1,
        "tvdb": 2}); None when Jellyfin has no such item."""
        want = {k: str(v).lower() for k, v in ids.items() if v}
        kind_param = {"Recursive": "true", "IncludeItemTypes": "Movie" if kind == MOVIE else "Series", "Fields": "ProviderIds"}
        # by name first (one small answer); then the whole list, since Jellyfin may show the title in another language
        for params in ({"SearchTerm": name, "Limit": 50}, {}):
            for item in self._get("/Items", **kind_param, **params).get("Items") or []:
                have = {k.lower(): str(v).lower() for k, v in (item.get("ProviderIds") or {}).items()}
                if any(have.get(k) == v for k, v in want.items()):
                    return item.get("Id")
        return None

    def web_link(self, item_id: str, server_id: str, base: str | None = None) -> str:
        """The item's page in Jellyfin's web app (the route its own links use)."""
        return f"{(base or self.url).rstrip('/')}/web/#/details?id={item_id}&serverId={server_id}"

    def check(self) -> tuple[bool, str]:
        try:
            info = self._get("/System/Info")
            return True, f"Jellyfin {info.get('Version', '')}".strip()
        except httpx.HTTPStatusError as e:
            return False, "hibás kulcs" if e.response.status_code in (401, 403) else f"HTTP {e.response.status_code}"
        except httpx.HTTPError as e:
            return False, type(e).__name__
