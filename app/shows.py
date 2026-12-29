"""Standalone mode: series are identified by TMDB itself, without Sonarr; the counterpart of movies.TmdbMovies.

The rows keep Sonarr's key, the TVDB id, so both modes mean the same series by the same row. A series TMDB knows no
TVDB id for is keyed by its TMDB id as a negative number."""
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from . import arr
from .movies import _DISC, IMAGES, TmdbMovies, norm

log = logging.getLogger("balimedia.shows")


def name_of(release_name: str) -> str | None:
    """'Tracker.2024.S04E06.Blind.Spot.1080p-X' -> 'Tracker 2024'. None when no season or episode is marked: those are
    matches and daily shows, and a series found for one of them is a wrong one."""
    mark = next((m for m in (p.search(release_name) for p in (arr._EP, arr._SEASONS, arr._SEASON)) if m), None)
    if not mark:
        return None
    return " ".join(re.sub(r"[._()\[\]]+", " ", release_name[:mark.start()]).split()).strip(" -") or None


def _year(show: dict) -> int:
    first = show.get("first_air_date") or ""
    return int(first[:4]) if first[:4].isdigit() else 0


def as_lookup(d: dict) -> dict:
    """TMDB series details -> the fields of a Sonarr lookup result that the app reads."""
    ids = d.get("external_ids") or {}
    images = [{"coverType": kind, "remoteUrl": f"{IMAGES}/{size}{d[key]}"}
              for kind, key, size in (("poster", "poster_path", "w500"), ("fanart", "backdrop_path", "w1280")) if d.get(key)]
    runtime = (d.get("episode_run_time") or [None])[0] or (d.get("last_episode_to_air") or {}).get("runtime")
    return {
        "title": d.get("name") or d.get("original_name") or "", "originalTitle": d.get("original_name"), "year": _year(d) or None,
        "tvdbId": ids.get("tvdb_id") or -d["id"], "tmdbId": d["id"], "imdbId": ids.get("imdb_id") or None,
        "overview": d.get("overview"), "runtime": runtime, "genres": [g["name"] for g in d.get("genres", [])],
        "network": next((n["name"] for n in d.get("networks", [])), None),
        "ratings": {"tmdb": {"value": d.get("vote_average")}}, "images": images,
        "remotePoster": next((i["remoteUrl"] for i in images if i["coverType"] == "poster"), None),
        "seasons": [{"seasonNumber": s["season_number"]} for s in d.get("seasons", [])],
    }


class TmdbShows(TmdbMovies):
    kind = arr.SERIES

    def __init__(self, client, language: str = ""):
        super().__init__(client, language)
        self._pages: dict[tuple, tuple[float, dict]] = {}  # (path, language) -> (when, answer)

    def wants(self, release_name: str) -> bool:
        """Only what marks its season or episode goes on the list of new releases."""
        return bool(name_of(release_name))

    def parse_title(self, release_name: str) -> str | None:
        return name_of(release_name)

    def by_id(self, tmdb_id: int) -> dict | None:
        details = self._get(f"/tv/{tmdb_id}", language="en-US", append_to_response="external_ids")
        return as_lookup(details) if details else None

    def _search(self, query: str, language: str, **params) -> list[dict]:
        return self._get("/search/tv", query=query, language=language, **params).get("results", [])

    def _by_imdb(self, imdb: str) -> int | None:
        found = self._get(f"/find/{imdb}", external_source="imdb_id")
        if found.get("tv_results"):
            return found["tv_results"][0]["id"]
        episode = found.get("tv_episode_results")  # some uploaders give the episode's id
        return episode[0].get("show_id") if episode else None

    def _by_name(self, term: str) -> int | None:
        """The series called exactly this. A year at the end belongs to the release ('Tracker 2024') or to the title
        ('Yellowstone 1923'). Of several with the same name the newest one that has started."""
        name, _, year = term.rpartition(" ")
        if name and re.fullmatch(r"(19|20)\d{2}", year):
            hits = [s for s in self._called(name, first_air_date_year=year) or self._called(name) if abs(_year(s) - int(year)) <= 1]
            if hits:
                return self._newest(term, hits)
        return self._newest(term, self._called(term))

    def _called(self, name: str, **params) -> list[dict]:
        wanted, hits = norm(name), {}
        for language in self.languages:
            for s in self._search(name, language, **params):
                if wanted and wanted in (norm(s.get("name")), norm(s.get("original_name"))):
                    hits[s["id"]] = s
        return list(hits.values())

    def _newest(self, term: str, hits: list[dict]) -> int | None:
        if not hits:
            return None
        soon = (date.today() + timedelta(days=2)).isoformat()  # time zones
        started = [s for s in hits if "" < (s.get("first_air_date") or "") <= soon]
        best = max(started or hits, key=lambda s: s.get("first_air_date") or "")
        if len(hits) > 1:
            log.info("%d series are called %s, took the newest: %s (%s)", len(hits), term, best["id"], best.get("first_air_date"))
        return best["id"]

    # --- the page of one series ---

    def search(self, text: str) -> list[dict]:
        """What the user typed -> series, in TMDB's order, with names in the chosen language."""
        found = self._typed(text, "first_air_date_year")
        return [{"tmdb_id": s["id"], "title": s.get("name") or s.get("original_name") or "", "year": _year(s) or None,
                 "original": s.get("original_name"), "overview": s.get("overview"),
                 "poster": f"{IMAGES}/w500{s['poster_path']}" if s.get("poster_path") else None} for s in found]

    def _cached(self, path: str, language: str) -> dict:
        when, answer = self._pages.get((path, language), (0, {}))
        if time.monotonic() - when > PAGE_CACHE_S or not answer:
            answer = self._get(path, language=language)
            self._pages[path, language] = (time.monotonic(), answer)
        return answer

    def names(self, tmdb_id: int) -> set[str]:
        """The names a release may carry: English, translated, original."""
        found = [self._cached(f"/tv/{tmdb_id}", language) for language in self.languages]
        return {d.get(k) for d in found for k in ("name", "original_name")} - {None, ""}

    def seasons(self, tmdb_id: int) -> list[dict]:
        """Newest first, the specials (season 0) last; without those that have no episode yet."""
        found = self._cached(f"/tv/{tmdb_id}", self.languages[0]).get("seasons", [])
        out = [{"n": s["season_number"], "count": s["episode_count"], "date": s.get("air_date") or ""} for s in found if s.get("episode_count")]
        return sorted(out, key=lambda s: (s["n"] != 0, s["n"]), reverse=True)

    def episodes(self, tmdb_id: int, season: int) -> list[dict]:
        """[{"n", "name", "date"}]; the English name where the translation is only a number ('18. epizód')."""
        path = f"/tv/{tmdb_id}/season/{season}"
        eps = self._cached(path, self.languages[0]).get("episodes", [])
        english = {}
        if len(self.languages) > 1 and any(_numbered(e) for e in eps):
            english = {e["episode_number"]: e.get("name") for e in self._cached(path, "en").get("episodes", [])}
        return [{"n": e["episode_number"], "date": e.get("air_date") or "",
                 "name": (english.get(e["episode_number"]) if _numbered(e) else None) or e.get("name") or ""} for e in eps]


PAGE_CACHE_S = 3600
FULL = arr.FULL


def _numbered(e: dict) -> bool:
    """'18. epizód', 'Episode 18': TMDB fills these in when nobody has translated the name."""
    return bool(re.fullmatch(rf"\W*(\w+\W+)?0*{e['episode_number']}(\W+\w+)?\W*", e.get("name") or ""))


def belongs(release: dict, imdb: str | None, names: set[str], year: int | None) -> bool:
    """Is this search result the series? The tracker's IMDb id decides; without one the name before the season mark."""
    if imdb and arr.imdb_of(release):
        return arr.imdb_of(release) == imdb
    called, wanted = norm(name_of(release["title"])), {norm(n) for n in names} - {""}
    return called in wanted | {f"{n}{y}" for n in wanted for y in ((year or 0) - 1, year, (year or 0) + 1) if year}


def ask_trackers(prowlarr, queries, trackers: dict[int, list[int]]) -> tuple[dict[int, list[dict]], set[int]]:
    """Every query on every tracker ({indexer id: categories}) -> ({indexer id: results}, the ones that failed)."""
    failed = set()

    def ask(job):
        i, query = job
        try:
            return i, prowlarr.search_tv(query, i, trackers[i])
        except Exception as e:  # one dead tracker must not hide the others
            log.warning("series search failed on indexer %s: %s", i, type(e).__name__)
            failed.add(i)
            return i, []

    out = {i: [] for i in trackers}
    with ThreadPoolExecutor(4) as pool:
        for i, results in pool.map(ask, [(i, q) for i in trackers for q in queries]):
            out[i] += results
    return out, failed


def season_view(season: int, eps: list[dict], rels: list[dict], fits, have: dict[str, int], today: str, coming=frozenset()) -> dict:
    """One season: every episode with its state, and the numbers the trackers use but TMDB does not know.
    have (on the disk) · queued (`coming`: in the download client) · get (fits the filters) · pack (only inside a season pack) · other (offered, but does not fit)
    · soon (not aired) · none."""
    mark = f"S{season:02d}"
    offers: dict[str, list[dict]] = {}
    for r in rels:
        for code in filter(None, r["episodes"].split(",")):
            if code[:3] == mark:
                offers.setdefault(code, []).append(r)
    packs = packs_of(rels, season, fits) or [r for r in offers.get(mark, []) if fits(r)]  # in the order a download takes them
    rows = []
    for e in eps:
        code = f"{mark}E{e['n']:02d}"
        mine = offers.get(code, [])
        good = [r for r in mine if fits(r)]
        state = ("have" if code in have else "queued" if code in coming else "get" if good else "soon" if not e["date"] or e["date"] > today
                 else "pack" if packs else "other" if mine or offers.get(mark) else "none")
        best = have.get(code) if state == "have" else max((r["resolution"] for r in good or (packs if state == "pack" else [])), default=0)
        first = next(iter(good), None) if state == "get" else next(iter(packs), None) if state == "pack" else None
        rows.append(dict(e, code=code, state=state, best=best, peers=first and first["peers"]))
    known = {r["code"] for r in rows}
    return {"eps": rows, "packs": len(packs), "pack_best": max((r["resolution"] for r in packs), default=0),
            "unknown": sorted(c for c in offers if len(c) > 3 and c not in known) if eps else []}


_CROSS = re.compile(r"(?i)(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])")
VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".mpg", ".mpeg")


def file_codes(path: str) -> list[str]:
    """The episodes a file inside a release holds, from its own name: 'x.s01e02.avi', '1x02 - Title.mkv'."""
    name = path.rsplit("/", 1)[-1]
    codes = [c for c in arr.ep_codes(name) if len(c) > 3]
    m = None if codes else _CROSS.search(name)
    return codes or ([f"S{int(m[1]):02d}E{int(m[2]):02d}"] if m else [])


def _good(rels: list[dict], fits, tracker: str) -> list[dict]:
    """What may be downloaded without the user picking it, in the order of the page (best first)."""
    return [r for r in rels if fits(r) and r["peers"] and not _DISC.search(r["name"]) and tracker in ("", r["indexer"])]


def packs_of(rels: list[dict], season: int, fits, tracker: str = "") -> list[dict]:
    """Season packs, sharpest first, then the ones with fewer other seasons in them."""
    found = [r for r in _good(rels, fits, tracker) if f"S{season:02d}" in r["episodes"].split(",")]
    return sorted(found, key=lambda r: (-r["resolution"], r["episodes"].count(",")))


def plan(season: int, missing: list[str], untouched: bool, rels: list[dict], fits, tracker: str = "") -> tuple[list[tuple[dict, list[str]]], list[str]]:
    """How to get these episodes -> ([(release, its codes)], codes to take out of a season pack).
    untouched: nothing of the season is there yet and all of it is wanted: then the pack comes first."""
    if untouched and packs_of(rels, season, fits, tracker):
        return [], missing
    picks, left = [], list(missing)
    single = [r for r in _good(rels, fits, tracker) if len(r["episodes"]) > 3 and "E" in r["episodes"]]
    single.sort(key=lambda r: -r["resolution"])  # stable: the page's order decides between equals
    for code in missing:
        if code not in left:
            continue  # came with an earlier double episode
        best = next((r for r in single if code in r["episodes"].split(",")), None)
        if best:
            codes = best["episodes"].split(",")
            picks.append((best, codes))
            left = [c for c in left if c not in codes]
    return picks, left


def whole(season: int) -> list[str]:
    """Every possible episode of a season: to take one season out of a pack of several."""
    return [f"S{season:02d}E{n:02d}" for n in range(1000)]


def span(codes: list[str]) -> str:
    """['S04E01', 'S04E02', 'S04E03'] -> 'S04E01–E03'; with gaps or several seasons a count."""
    if len(codes) < 2:
        return codes[0] if codes else "teljes kiadás"
    first, last = codes[0], codes[-1]
    if first[:3] == last[:3] and int(last[4:]) - int(first[4:]) == len(codes) - 1:
        return f"{first}–{last[3:]}"
    return f"{first[:3]} · {len(codes)} rész" if first[:3] == last[:3] else f"{first[:3]}–{last[:3]} · {len(codes)} rész"
