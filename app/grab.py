"""Download from a chosen tracker, or one exact release, through Radarr/Sonarr's interactive search.

Radarr/Sonarr stay in charge of the download, so the file is imported and tracked as usual;
we only pick which of their search results gets grabbed.
"""
import json

from .arr import MOVIE, Library, from_tracker


class GrabError(Exception):
    pass


def ensure_in_library(lib: Library, title, profile: int, root: str, monitor: str) -> int:
    """Library id of the title, adding it (monitored, without an automatic search) if missing."""
    existing = lib.find(title["ext_id"])
    if existing:
        return existing["id"]
    return lib.add(json.loads(title["lookup_json"]), profile, root, monitor, search=False)["id"]


def season_of(lib: Library, release_name: str) -> int | None:
    return ((lib.parse(release_name).get("parsedEpisodeInfo") or {}).get("seasonNumber"))


def best_from_tracker(lib: Library, arr_id: int, tracker: str, seasons: set[int]) -> list[dict]:
    """Best approved releases from one tracker: one for a movie; per season for a series, without
    grabbing the same episode twice (a season pack covers the whole season)."""
    if lib.kind == MOVIE:
        ok = [r for r in lib.releases(arr_id) if r["approved"] and from_tracker(r, tracker)]
        return sorted(ok, key=lambda r: r["releaseWeight"])[:1]
    picked = []
    for season in sorted(seasons):
        covered: set = set()
        ok = [r for r in lib.releases(arr_id, season)
              if r["approved"] and from_tracker(r, tracker) and r.get("mappedSeasonNumber") == season]
        for r in sorted(ok, key=lambda r: r["releaseWeight"]):
            eps = set(r.get("mappedEpisodeNumbers") or [])
            if "ALL" in covered or (eps and eps <= covered):
                continue
            if r.get("fullSeason"):
                if covered:
                    continue  # episodes already picked; don't add an overlapping pack
                covered.add("ALL")
            covered |= eps
            picked.append(r)
    return picked


def grab_exact(lib: Library, arr_id: int, release_row) -> dict:
    """Grab the very release the user clicked, matched by guid in the app's own search results."""
    season = season_of(lib, release_row["name"]) if lib.kind != MOVIE else None
    for r in lib.releases(arr_id, season):
        if r["guid"] == release_row["guid"]:
            lib.grab(r)
            return r
    raise GrabError("A Radarr/Sonarr keresése nem adta vissza ezt a kiadást.")


def release_codes(r: dict) -> set[str]:
    """Episode codes of a Sonarr search result (a season pack → 'S04')."""
    season = r.get("mappedSeasonNumber")
    if season is None:
        return set()
    if r.get("fullSeason"):
        return {f"S{season:02d}"}
    return {f"S{season:02d}E{e:02d}" for e in r.get("mappedEpisodeNumbers") or []}


def new_episode_picks(lib: Library, arr_id: int, tracker: str, new_eps: list[str]) -> list[dict]:
    """Best approved releases (from `tracker`, or any when '') that cover the new episodes, nothing more."""
    want = set(new_eps)
    seasons = {int(c[1:3]) for c in want}
    picks = best_from_tracker(lib, arr_id, tracker, seasons)

    def covers(r):
        codes = release_codes(r)
        return any(c in codes or c[:3] in codes for c in want)

    return [r for r in picks if covers(r)]


def _episodes_when_ready(lib: Library, series_id: int, wait_s: float = 40, sleep=None) -> list[dict]:
    """Sonarr fills a freshly added series' episode list in the background; wait for it."""
    import time
    sleep = sleep or time.sleep
    deadline = time.monotonic() + wait_s
    while True:
        eps = lib.episodes(series_id)
        if eps or time.monotonic() > deadline:
            return eps
        sleep(2)


def push_first(lib: Library, candidates: list[dict]) -> dict | None:
    """Hand candidates to the app one by one; stop at the first it approves (and so downloads)."""
    for c in candidates:
        verdict = lib.push(c)
        if verdict.get("approved"):
            return dict(verdict, title=verdict.get("title") or c["title"])
    return None


def request_selection(lib: Library, title, tracker: str, seasons: set[int], eps: set[str],
                      profile: int, root: str, sleep=None, fallback=None) -> list[dict]:
    """Download whole seasons and/or single episodes of a series.
    Adds the series unmonitored if needed, monitors exactly the selection, then grabs the best approved
    releases from `tracker` (any when ''): per season like a request, per episode without season packs.
    The trackers answer Sonarr's season search with their newest ~40 items only, so an older season is
    often invisible to it: then `fallback(code)` gives our own results for 'S01' / 'S01E02' to push."""
    arr_id = ensure_in_library(lib, title, profile, root, monitor="none")
    episodes = _episodes_when_ready(lib, arr_id, sleep=sleep)
    by_code = {f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}": e["id"] for e in episodes}
    ids = [i for c, i in by_code.items() if c in eps or int(c[1:3]) in seasons]
    lib.monitor(arr_id, seasons, ids)

    picks = best_from_tracker(lib, arr_id, tracker, seasons) if seasons else []
    singles = {c for c in eps if int(c[1:3]) not in seasons}
    for season in sorted({int(c[1:3]) for c in singles}):
        got: set[str] = set()
        ok = [r for r in lib.releases(arr_id, season)
              if r["approved"] and from_tracker(r, tracker) and not r.get("fullSeason")
              and r.get("mappedSeasonNumber") == season]
        for r in sorted(ok, key=lambda r: r["releaseWeight"]):
            codes = release_codes(r) & singles
            if codes and not codes & got:
                picks.append(r)
                got |= codes
    for r in picks:
        lib.grab(r)
    if fallback:
        got_seasons = {r.get("mappedSeasonNumber") for r in picks}  # episodes of a season count too
        got_eps = set().union(*(release_codes(r) for r in picks)) if picks else set()
        missing = ([f"S{n:02d}" for n in sorted(seasons - got_seasons)] +
                   sorted(c for c in singles if c not in got_eps and c[:3] not in got_eps))
        for code in missing:
            pushed = push_first(lib, fallback(code))
            if pushed:
                picks.append(pushed)
    return picks
