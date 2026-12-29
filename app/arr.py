"""Thin clients for Prowlarr, Sonarr and Radarr. All three share the *arr API style."""
import re
from urllib.parse import urlsplit, urlunsplit

import httpx

MOVIE, SERIES = "movie", "series"
CATEGORIES = (2000, 5000)  # Newznab: 2000 = movies, 5000 = TV
DEFAULT_CATS = {MOVIE: [2000], SERIES: [5000]}  # when no tracker category is chosen on the settings page
FULL = 15  # a tracker answers a search with 15-25 releases at most: this many may not be all


class Arr:
    def __init__(self, base_url: str, api_key: str, transport: httpx.BaseTransport | None = None,
                 timeout: float = 90):
        self.http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"X-Api-Key": api_key},
            timeout=timeout,
            transport=transport,
        )

    def get(self, path: str, timeout: float | None = None, **params):
        r = self.http.get(path, params=params, timeout=timeout or self.http.timeout)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict):
        r = self.http.post(path, json=body)
        r.raise_for_status()
        return r.json()


class Prowlarr(Arr):
    def indexers(self) -> list[dict]:
        return self.get("/api/v1/indexer")

    def latest(self, indexer_id: int, categories=CATEGORIES) -> list[dict]:
        """Newest releases of one indexer in these categories (empty query = latest). Capped at ~15–25 per call."""
        return self.get(
            "/api/v1/search",
            query="",
            type="search",
            indexerIds=indexer_id,
            categories=list(categories),
        )

    def search_movie(self, query: str, indexer_id: int, chosen=()) -> list[dict]:
        """One tracker's releases for a movie; `query` is a name or '{ImdbId:tt…}' (Prowlarr's own syntax)."""
        return self._everywhere(MOVIE, "movie", query, indexer_id, chosen)

    def search_tv(self, query: str, indexer_id: int, chosen=()) -> list[dict]:
        """One tracker's releases of a series; `query` is "<name> S03" or '{ImdbId:tt…}' (a season next to the id is ignored)."""
        return self._everywhere(SERIES, "tvsearch", query, indexer_id, chosen)

    def _everywhere(self, kind: str, how: str, query: str, indexer_id: int, chosen) -> list[dict]:
        """In every category of this kind: the `chosen` ones only narrow the feed. A full answer may have left out some of the
        chosen ones, so these are then asked for apart."""
        ask = lambda cats: self.get("/api/v1/search", timeout=45, query=query, type=how, indexerIds=indexer_id, categories=cats)
        found = ask(DEFAULT_CATS[kind] + [c for c in chosen if c not in DEFAULT_CATS[kind]])
        if len(found) >= FULL and chosen:
            found = list({r["guid"]: r for r in ask(list(chosen)) + found}.values())
        return found

    def search_series(self, query: str, indexer_ids) -> list[dict]:
        """TV releases the trackers return for a name. Capped (~40, newest first): one season at most."""
        return self.get("/api/v1/search", timeout=120, query=query, type="tvsearch",
                        indexerIds=list(indexer_ids), categories=[5000])

    def search_seasons(self, title: str, seasons, indexer_ids) -> list[dict]:
        """Releases of every season, one "<title> S03" search each (4 at a time), without duplicates.
        A bare name search only reaches the newest season or two, because of the cap."""
        from concurrent.futures import ThreadPoolExecutor
        queries = [f"{title} S{s:02d}" for s in sorted(seasons)] or [title]
        with ThreadPoolExecutor(4) as pool:
            batches = list(pool.map(lambda q: self.search_series(q, indexer_ids), queries))
        out = {}
        for r in (r for batch in batches for r in batch):
            out.setdefault(r["guid"], r)
        return list(out.values())


class Library(Arr):
    """Radarr (kind=movie) or Sonarr (kind=series)."""

    def __init__(self, kind: str, base_url: str, api_key: str, transport=None, timeout: float = 90):
        super().__init__(base_url, api_key, transport, timeout)
        self.kind = kind

    def lookup(self, term: str) -> list[dict]:
        return self.get(f"/api/v3/{self.kind}/lookup", term=term)

    def parse(self, release_title: str) -> dict:
        return self.get("/api/v3/parse", title=release_title)

    def parse_title(self, release_title: str) -> str | None:
        """Clean title from a release name, using the app's own parser."""
        info = self.parse(release_title)
        if self.kind == MOVIE:
            parsed = info.get("parsedMovieInfo") or {}
            name, year = parsed.get("movieTitle"), parsed.get("year")
            return f"{name} {year}" if name and year else name
        parsed = info.get("parsedEpisodeInfo") or {}
        return parsed.get("seriesTitle")

    def add(self, lookup_item: dict, profile_id: int, root: str, monitor: str = "all",
            search: bool = True) -> dict:
        body = dict(lookup_item, qualityProfileId=profile_id, rootFolderPath=root, monitored=True)
        if self.kind == MOVIE:
            body["addOptions"] = {"searchForMovie": search}
        else:
            body["seasonFolder"] = True
            body["addOptions"] = {"searchForMissingEpisodes": search, "monitor": monitor}
        return self.post(f"/api/v3/{self.kind}", body)

    def find(self, ext_id: int) -> dict | None:
        """The library entry for a tmdbId (movie) / tvdbId (series), if present."""
        key = "tmdbId" if self.kind == MOVIE else "tvdbId"
        found = self.get(f"/api/v3/{self.kind}", **{key: ext_id})
        return found[0] if found else None

    def releases(self, arr_id: int, season: int | None = None) -> list[dict]:
        """Interactive search: every release the app can see, with its own ranking (releaseWeight, 0 = best)."""
        if self.kind == MOVIE:
            return self.get("/api/v3/release", timeout=180, movieId=arr_id)
        return self.get("/api/v3/release", timeout=180, seriesId=arr_id, seasonNumber=season)

    def profiles(self) -> list[dict]:
        return self.get("/api/v3/qualityprofile")

    def root_folders(self) -> list[dict]:
        return self.get("/api/v3/rootfolder")

    def put(self, path: str, body: dict):
        r = self.http.put(path, json=body)
        r.raise_for_status()
        return r.json()

    def episodes(self, series_id: int) -> list[dict]:
        return self.get("/api/v3/episode", seriesId=series_id)

    def monitor(self, series_id: int, seasons: set[int], episode_ids: list[int]) -> None:
        """Turn monitoring on for whole seasons (future episodes too) and for single episodes.
        The series itself must be monitored too, or Sonarr ignores its monitored episodes."""
        if seasons or episode_ids:
            series = self.get(f"/api/v3/series/{series_id}")
            for s in series["seasons"]:
                if s["seasonNumber"] in seasons:
                    s["monitored"] = True
            series["monitored"] = True
            self.put(f"/api/v3/series/{series_id}", series)
        if episode_ids:
            self.put("/api/v3/episode/monitor", {"episodeIds": episode_ids, "monitored": True})

    def grab(self, release: dict) -> dict:
        return self.post("/api/v3/release", {"guid": release["guid"], "indexerId": release["indexerId"]})

    def push(self, release: dict) -> dict:
        """Hand a release found through Prowlarr to the app (release/push). The app judges it by its own
        rules (profile, language, monitored) and downloads it when approved. Returns its verdict."""
        name = f"{release['indexer']} (Prowlarr)"
        indexer = next((i for i in self.get("/api/v3/indexer") if i["name"] == name), None)
        url = release["downloadUrl"]
        base = next((f.get("value") for f in (indexer or {}).get("fields", []) if f["name"] == "baseUrl"), None)
        if base:  # Prowlarr's link carries the address *we* reach it on; the app may know it by another name
            b, u = urlsplit(base), urlsplit(url)
            url = urlunsplit((b.scheme, b.netloc, u.path, u.query, u.fragment))
        out = self.post("/api/v3/release/push", {
            "title": release["title"], "downloadUrl": url, "protocol": release["protocol"],
            "publishDate": release["publishDate"], "size": release.get("size"), "indexer": name,
            "indexerId": indexer["id"] if indexer else 0})
        return out[0] if isinstance(out, list) else out


def from_tracker(release: dict, tracker: str) -> bool:
    """Radarr/Sonarr name the indexer 'Tracker (Prowlarr)'; Prowlarr names it 'Tracker'."""
    return release.get("indexer", "").lower().startswith(tracker.lower())


def kind_of(release: dict) -> str | None:
    for cat in release.get("categories", []):
        if 2000 <= cat["id"] < 3000:
            return MOVIE
        if 5000 <= cat["id"] < 6000:
            return SERIES
    return None


def imdb_of(release: dict) -> str | None:
    n = release.get("imdbId") or 0
    return f"tt{n:07d}" if n else None


# A stated number wins over "UHD"/"4K": "1080p.UHD.BluRay" is a 1080p encode of a UHD disc.
_RES = [(re.compile(r"(?i)(?<![a-z0-9])2160p(?![a-z0-9])"), 2160),
        (re.compile(r"(?i)(?<![a-z0-9])1080[pi](?![a-z0-9])"), 1080),
        (re.compile(r"(?i)(?<![a-z0-9])720p(?![a-z0-9])"), 720),
        (re.compile(r"(?i)(?<![a-z0-9])(576p|480p)(?![a-z0-9])"), 480),
        (re.compile(r"(?i)(?<![a-z0-9])(4k|uhd)(?![a-z0-9])"), 2160),
        (re.compile(r"(?i)(?<![a-z0-9])(dvdrip|xvid|sdtv)(?![a-z0-9])"), 480)]


def resolution_of(name: str) -> int:
    """Vertical resolution from a release name; 0 = not stated (treated as below any minimum)."""
    for pattern, res in _RES:
        if pattern.search(name):
            return res
    return 0


def is_hungarian(name: str) -> bool:
    """Hungarian audio, judged from the release name (HUN / HuN / Hungarian tag)."""
    from .langs import matches
    return matches(name, "hu")


_EP = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})E(\d{1,3})((?:-?E?\d{1,3})*)(?![0-9])")
_SEASONS = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})-S(\d{1,2})(?![0-9])")
_SEASON = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})(?![0-9E])")


def ep_codes(name: str) -> list[str]:
    """What a series release contains, as codes: ['S04E05'], ['S04E01', 'S04E02'], a pack ['S04'],
    a multi-season pack ['S01', 'S02']. [] when the name says nothing (daily shows, movies)."""
    m = _EP.search(name)
    if m:
        season, first, rest = int(m.group(1)), int(m.group(2)), m.group(3)
        eps = [first]
        if rest:
            nums = [int(n) for n in re.findall(r"\d+", rest)]
            if rest.startswith("-") and len(nums) == 1:  # S01E01-E03 / S01E01-03 = range
                eps = list(range(first, nums[0] + 1)) if nums[0] >= first else eps
            else:
                eps += nums
        return [f"S{season:02d}E{e:02d}" for e in sorted(set(eps))]
    m = _SEASONS.search(name)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return [f"S{s:02d}" for s in range(a, b + 1)] if b >= a else []
    m = _SEASON.search(name)
    return [f"S{int(m.group(1)):02d}"] if m else []


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def same_series(release_name: str, title: str, year: int | None, imdb: str | None, release_imdb: int = 0) -> bool:
    """Does a release from a name search belong to this series? Same IMDb id, or the name before the
    SxxEyy / Sxx part equals the title (with or without its year)."""
    if imdb and release_imdb and f"tt{release_imdb:07d}" == imdb:
        return True
    m = re.search(r"(?i)[ ._-]S\d{1,2}(?:E\d{1,3}|-S\d{1,2}|[ ._-]|$)", release_name)
    if not m:
        return False
    prefix = _norm(release_name[:m.start()])
    base = _norm(re.sub(r"\(\d{4}\)", "", title))
    return prefix in {base, f"{base}{year}" if year else base}
