"""Prowlarr's API, and what a release says about itself: its kind, resolution and episodes."""
import re

import httpx

MOVIE, SERIES = "movie", "series"
CATEGORIES = (2000, 5000)  # Newznab: 2000 = movies, 5000 = TV
DEFAULT_CATS = {MOVIE: [2000], SERIES: [5000]}  # when no tracker category is chosen on the settings page
FULL = 15  # a tracker answers a search with 15-25 releases at most: this many may not be all


class Prowlarr:
    def __init__(self, base_url: str, api_key: str, transport: httpx.BaseTransport | None = None, timeout: float = 90):
        self.http = httpx.Client(base_url=base_url.rstrip("/"), headers={"X-Api-Key": api_key}, timeout=timeout, transport=transport)

    def get(self, path: str, timeout: float | None = None, **params):
        r = self.http.get(path, params=params, timeout=timeout or self.http.timeout)
        r.raise_for_status()
        return r.json()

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


# a further number counts only when no letter follows: "S01E01-1080p" is one episode
_EP = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})E(\d{1,3})(?![0-9])((?:-?E\d{1,3}(?![0-9])|-\d{1,3}(?![0-9a-z]))*)")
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

