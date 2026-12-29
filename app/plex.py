"""Plex: the same service as jellyfin.py (find a title by its ids, link to its page, list the movies, start a scan),
and the sign-in that gets the server's token, so nobody has to dig it out of Plex by hand."""
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx

from .arr import MOVIE, SERIES

log = logging.getLogger("balimedia.plex")
PRODUCT = "balimedia"
_OLD_GUID = re.compile(r"(imdb|themoviedb|thetvdb)://([a-z0-9]+)")  # libraries still on a legacy agent
_OLD_NAMES = {"imdb": "imdb", "themoviedb": "tmdb", "thetvdb": "tvdb"}
_RANGES = {"smpte2084": "HDR10", "arib-std-b67": "HLG"}
_KINDS = {1: "Video", 2: "Audio", 3: "Subtitle"}


def ids_of(item: dict) -> dict[str, str]:
    """{'imdb': 'tt…', 'tmdb': '1', 'tvdb': '2'}, as far as Plex knows them."""
    found = {k: v for k, _, v in (g.get("id", "").partition("://") for g in item.get("Guid") or []) if v}
    old = _OLD_GUID.search(item.get("guid") or "")
    return found or ({_OLD_NAMES[old[1]]: old[2]} if old else {})


def _stream(s: dict) -> dict:
    """A Plex stream in Jellyfin's words, which media.version reads."""
    codec = {"dca": "dts"}.get(s.get("codec"), s.get("codec"))
    return {"Type": _KINDS.get(s.get("streamType")), "Codec": codec, "Language": s.get("languageCode"),
            "Width": s.get("width"), "Height": s.get("height"),
            "ChannelLayout": (s.get("audioChannelLayout") or "").split("(")[0] or None,
            "VideoRangeType": "DOVI" if s.get("DOVIPresent") else _RANGES.get(s.get("colorTrc"), "SDR")}


def _source(m: dict) -> dict:
    parts = m.get("Part") or [{}]
    return {"Path": parts[0].get("file"), "Size": sum(p.get("size") or 0 for p in parts),
            "MediaStreams": [_stream(s) for s in parts[0].get("Stream") or []]
            or [{"Type": "Video", "Codec": m.get("videoCodec"), "Width": m.get("width"), "Height": m.get("height")}]}


def folder_of(episode: str | None) -> str | None:
    """The series' folder from the file of one of its episodes (Plex only names that one)."""
    if not episode:
        return None
    above = episode.replace("\\", "/").rsplit("/", 1)[0]
    return above.rsplit("/", 1)[0] if re.fullmatch(r"(season|s|évad)\s*\d+|\d+\. évad|specials", above.rsplit("/", 1)[-1], re.I) else above



class Plex:
    name, label, inside = "plex", "Plex", "Plexben"

    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None, timeout: float = 10):
        self.url = url.rstrip("/")
        self.http = httpx.Client(base_url=self.url, timeout=timeout, transport=transport,
                                 headers={"X-Plex-Token": key, "Accept": "application/json"})
        self._ids: dict[str, tuple[float, dict]] = {}  # kind -> (when, {(id name, id): item}), for the play button
        self._details: dict[tuple, dict] = {}  # (item, when it changed) -> the item with its streams

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params)
        r.raise_for_status()
        return r.json().get("MediaContainer") or {}

    def _sections(self, kind: str) -> list[str]:
        want = "movie" if kind == MOVIE else "show"
        return [d["key"] for d in self._get("/library/sections").get("Directory") or [] if d.get("type") == want]

    def _items(self, kind: str) -> list[dict]:
        """Without those whose files are gone: Plex keeps them in its trash for a while."""
        return [i for key in self._sections(kind) for i in self._get(f"/library/sections/{key}/all", includeGuids=1).get("Metadata") or []
                if not i.get("deletedAt")]

    def server_id(self) -> str:
        return self._get("/identity").get("machineIdentifier") or ""

    def find(self, kind: str, name: str, ids: dict) -> str | None:
        """The item whose ids match one of `ids`. Plex cannot be asked by these, so the list is kept for 10 minutes;
        a title that is not in it is looked for in a fresh one."""
        want = [(k, str(v).lower()) for k, v in ids.items() if v]
        for max_age in (600, 30):
            when, known = self._ids.get(kind, (0, {}))
            if time.time() - when > max_age:
                known = {(k, v.lower()): i["ratingKey"] for i in self._items(kind) for k, v in ids_of(i).items()}
                self._ids[kind] = (time.time(), known)
            hit = next((known[w] for w in want if w in known), None)
            if hit:
                return hit
        return None

    def movies(self) -> list[dict]:
        """Every movie with its files, in the shape Jellyfin gives. Only a new or changed one is asked for its streams."""
        items = self._items(MOVIE)
        stamp = lambda i: (i["ratingKey"], i.get("updatedAt"))
        todo = [i["ratingKey"] for i in items if stamp(i) not in self._details]
        for n in range(0, len(todo), 50):
            for d in self._get(f"/library/metadata/{','.join(todo[n:n + 50])}").get("Metadata") or []:
                self._details[stamp(d)] = d
        self._details = {stamp(i): self._details[stamp(i)] for i in items if stamp(i) in self._details}
        out = []
        for i in items:
            media = [m for m in self._details.get(stamp(i), i).get("Media") or [] if not m.get("deletedAt")]
            added = datetime.fromtimestamp(i.get("addedAt") or 0, timezone.utc).isoformat()
            out.append({"Id": i["ratingKey"], "Name": i.get("title"), "ProductionYear": i.get("year"), "DateCreated": added,
                        "ProviderIds": ids_of(i), "ImageTags": {"Primary": i["thumb"]} if i.get("thumb") else {},
                        "MediaSources": [_source(m) for m in media]})
        return out

    def shows(self) -> list[dict]:
        """Every series with its episodes, in the shape Jellyfin gives."""
        eps, files = {}, {}
        for key in self._sections(SERIES):
            for e in self._get(f"/library/sections/{key}/all", type=4).get("Metadata") or []:
                media = [m for m in e.get("Media") or [] if not m.get("deletedAt")]
                if media and not e.get("deletedAt") and e.get("parentIndex") is not None and e.get("index") is not None:
                    files.setdefault(e.get("grandparentRatingKey"), next((p["file"] for m in media for p in m.get("Part") or [] if p.get("file")), None))
                    big = max(media, key=lambda m: m.get("width") or 0)
                    eps.setdefault(e.get("grandparentRatingKey"), []).append(
                        {"s": e["parentIndex"], "e": e["index"], "to": None, "w": big.get("width"), "h": big.get("height"),
                         "files": [p["file"] for m in media for p in m.get("Part") or [] if p.get("file")]})
        return [{"Id": i["ratingKey"], "Name": i.get("title"), "ProductionYear": i.get("year"),
                 "DateCreated": datetime.fromtimestamp(i.get("addedAt") or 0, timezone.utc).isoformat(), "ProviderIds": ids_of(i),
                 "ImageTags": {"Primary": i["thumb"]} if i.get("thumb") else {}, "Episodes": eps.get(i["ratingKey"], []),
                 "Path": folder_of(files.get(i["ratingKey"]))}
                for i in self._items(SERIES)]

    def poster(self, item_id: str) -> tuple[bytes, str]:
        r = self.http.get("/photo/:/transcode", params={"width": 400, "height": 600, "url": f"/library/metadata/{item_id}/thumb"})
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "image/jpeg")

    def refresh(self) -> None:
        """Start a scan of the movie and series libraries (it only looks for changes)."""
        for key in self._sections(MOVIE) + self._sections(SERIES):
            self.http.get(f"/library/sections/{key}/refresh").raise_for_status()

    def web_link(self, item_id: str, server_id: str, base: str | None = None) -> str:
        """The item's page in the server's own web app."""
        key = quote(f"/library/metadata/{item_id}", safe="")
        return f"{(base or self.url).rstrip('/')}/web/index.html#!/server/{server_id}/details?key={key}"

    def check(self) -> tuple[bool, str]:
        try:
            if self._get("/identity").get("claimed") is False:
                return False, "a Plex szerver még nincs fiókhoz kötve"
            return True, f"Plex {self._get('/').get('version', '').split('-')[0]}".strip()
        except httpx.HTTPStatusError as e:
            return False, "hibás kulcs" if e.response.status_code in (401, 403) else f"HTTP {e.response.status_code}"
        except (httpx.HTTPError, ValueError) as e:
            return False, type(e).__name__


class PlexError(Exception):
    """A sign-in problem, in words for the page. Never holds a token."""


class SignIn:
    """One sign-in on plex.tv: the user approves it in the browser, we ask until it is done."""
    LIFETIME_S = 900

    def __init__(self, client_id: str, transport: httpx.BaseTransport | None = None):
        self.client_id, self.started = client_id, time.time()
        self.http = httpx.Client(base_url="https://plex.tv/api/v2", timeout=10, transport=transport, headers={
            "Accept": "application/json", "X-Plex-Product": PRODUCT, "X-Plex-Client-Identifier": client_id})
        pin = self._ask("POST", "/pins", params={"strong": "true"})
        self.id, self.code = pin["id"], pin["code"]

    def _ask(self, method: str, path: str, **kw):
        try:
            r = self.http.request(method, path, **kw)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("plex.tv %s failed: %s", path.split("/")[1], type(e).__name__)
            raise PlexError("a plex.tv most nem válaszol") from None

    @property
    def url(self) -> str:
        return "https://app.plex.tv/auth#?" + urlencode({"clientID": self.client_id, "code": self.code, "context[device][product]": PRODUCT})

    @property
    def expired(self) -> bool:
        return time.time() - self.started > self.LIFETIME_S

    def token(self, server_id: str) -> str | None:
        """None until the user has approved it; then the token of this one server, not that of the whole account."""
        account = self._ask("GET", f"/pins/{self.id}", params={"code": self.code}).get("authToken")
        if not account:
            return None
        for r in self._ask("GET", "/resources", headers={"X-Plex-Token": account}):
            if r.get("clientIdentifier") == server_id and r.get("accessToken"):
                return r["accessToken"]
        raise PlexError("ez a Plex szerver nincs ehhez a fiókhoz kötve")
