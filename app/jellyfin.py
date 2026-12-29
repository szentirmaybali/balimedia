"""Jellyfin: the "Lejátszás" button on the detail page of a title that is on disk. It finds the title's item in
Jellyfin by its IMDb / TMDB / TVDB id (never by the name alone) and links to the item's page in Jellyfin's web
app, where its own Play button starts it."""
import logging

import httpx

from .arr import MOVIE

log = logging.getLogger("balimedia.jellyfin")


class Jellyfin:
    name, label, inside = "jellyfin", "Jellyfin", "Jellyfinben"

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

    def movies(self) -> list[dict]:
        """Every movie with its files."""
        return self._get("/Items", Recursive="true", IncludeItemTypes="Movie",
                         Fields="ProviderIds,MediaSources,DateCreated").get("Items") or []

    def shows(self) -> list[dict]:
        """Every series; `Episodes` = its episodes that have a file."""
        eps = {}
        for e in self._get("/Items", Recursive="true", IncludeItemTypes="Episode", Fields="Width,Height,MediaSources").get("Items") or []:
            if e.get("LocationType") != "Virtual" and e.get("ParentIndexNumber") is not None and e.get("IndexNumber") is not None:
                eps.setdefault(e.get("SeriesId"), []).append({"s": e["ParentIndexNumber"], "e": e["IndexNumber"], "to": e.get("IndexNumberEnd"),
                                                              "w": e.get("Width"), "h": e.get("Height"),
                                                              "files": [m["Path"] for m in e.get("MediaSources") or [] if m.get("Path")]})
        shows = self._get("/Items", Recursive="true", IncludeItemTypes="Series", Fields="ProviderIds,DateCreated,Path").get("Items") or []
        return [dict(s, Episodes=eps.get(s["Id"], [])) for s in shows]

    def poster(self, item_id: str) -> tuple[bytes, str]:
        r = self.http.get(f"/Items/{item_id}/Images/Primary", params={"maxWidth": 400})
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "image/jpeg")

    def refresh(self) -> None:
        """Start a library scan (it only looks for changes). Naming just the new file (/Library/Media/Updated) was not
        enough: a library that was empty when it was added never noticed its first movies."""
        r = self.http.post("/Library/Refresh")
        r.raise_for_status()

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
