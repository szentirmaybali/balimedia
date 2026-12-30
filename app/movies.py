"""Movies are identified by TMDB.

TmdbMovies answers the two questions ingest.match asks (`parse_title`, `lookup`), and hands back an object shaped like a
Radarr lookup result: earlier versions stored those (titles.lookup_json, read by db._enrich)."""
import logging
import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

import httpx

from .arr import MOVIE, imdb_of
from .tmdb import Tmdb, why

log = logging.getLogger("balimedia.movies")
IMAGES = "https://image.tmdb.org/t/p"

_YEAR = re.compile(r"(?<![a-zA-Z0-9])(?:19|20)\d{2}(?![a-zA-Z0-9])")
# where the technical part of a release name starts: a year after this is not the movie's year
_TECH = re.compile(r"(?i)(?<![a-z0-9])(2160p|1080[pi]|720p|576p|480p|4k|uhd|blu-?ray|bdrip|brrip|web-?dl|webrip|web|hdtv|"
                   r"dvdrip|dvd|remux|[xh][. ]?26[45]|hevc|xvid)(?![a-z0-9])")
_DATE = re.compile(r"[. _-](?:0[1-9]|1[0-2])[. _-](?:0[1-9]|[12]\d|3[01])(?![0-9])")


def name_and_year(release_name: str) -> tuple[str, int] | None:
    """'Blade.Runner.2049.2017.1080p.BluRay-X' -> ('Blade Runner 2049', 2017). None when the name states no year
    (too little to tell same-named movies apart) or a full date (a sports event or a daily show)."""
    tech = _TECH.search(release_name, 1)
    years = [m for m in _YEAR.finditer(release_name[:tech.start()] if tech else release_name) if m.start() > 0]
    if not years or _DATE.match(release_name, years[-1].end()):
        return None
    name = " ".join(re.sub(r"[._()\[\]]+", " ", release_name[:years[-1].start()]).split()).strip(" -")
    return (name, int(years[-1].group())) if name else None


_PACK = re.compile(r"(?i)(?<![a-z0-9])(collection|pack|trilogy|quadrilogy|anthology|trilogia|gyujtemeny|gyűjtemény|"
                   r"(?:19|20)\d{2}-(?:19|20)\d{2})(?![a-z0-9])")


def is_pack(release_name: str) -> bool:
    """Several movies in one release, judged from its name."""
    return bool(_PACK.search(release_name))


_DISC = re.compile(r"(?i)(?<![a-z0-9])(3d|bd-?(25|50|66|100)|dvd-?[59r]?|complete[. _-](?:uhd[. _-])?blu-?ray|iso|full[. _-]?disc)(?![a-z0-9])")


_CAMERA = re.compile(r"(?i)(?<![a-z0-9])(cam|camrip|hd-?cam|ts|hd-?ts|telesync|tc|hd-?tc|telecine|scr|screener|dvd-?scr|r5|"
                     r"workprint)(?![a-z0-9])")


def is_camera(release_name: str) -> bool:
    """Filmed in a cinema or leaked early: these come first, often called 1080p. Only looked for after the year, since
    'Cam' is also a movie."""
    years = [m.end() for m in _YEAR.finditer(release_name) if m.start() > 0]
    return bool(_CAMERA.search(release_name, years[-1] if years else 0))


def best(releases: list[dict], fits, tracker: str = "") -> dict | None:
    """What a Kérés downloads, from rows in the order of the movie's page (best first): a single movie that fits the
    filters and somebody shares. Whole discs, 3D versions and cinema recordings are left for the user to pick by hand."""
    return next((r for r in releases if fits(r) and r["peers"] and not is_pack(r["name"]) and not _DISC.search(r["name"])
                 and not is_camera(r["name"])
                 and (not tracker or r["indexer"] == tracker)), None)


def norm(title: str | None) -> str:
    """For comparing titles: no accents, case, spaces or punctuation."""
    text = unicodedata.normalize("NFKD", (title or "").replace("&", "and").lower())
    return "".join(c for c in text if c.isalnum())


def state_of(r: dict, status: str, imports: list[dict], files) -> str:
    """For a movie's table: is exactly this release there ('have'), on its way ('queued'), or neither ('get')?
    One we sent is known by itself (the same release of another tracker is not it); a file that was there before, by its name."""
    if r["sent"]:
        mine = [i for i in imports if r["name"].startswith(i["name"])]
        if any(i["path"] for i in mine):
            return "have"
        if status == "requested":
            return "queued"
        return "have" if status == "have" and not mine else "get"  # `mine` without a path: the user has deleted it
    name = norm(re.sub(r" [A-Z]{3}$", "", r["name"]))  # Prowlarr adds the language: "Film.2020.1080p.HuN-X HUN"
    return "have" if name in {norm(part) for f in files for part in (f.rsplit("/", 1)[-1].rsplit(".", 1)[0], *f.split("/")[-2:-1])} else "get"


def for_search(title: str) -> str:
    """The title as a tracker's search takes it: '&' and ':' made it find nothing ('Law & Order: X' -> 'Law Order X')."""
    return " ".join(re.sub(r"[^\w\s-]|_", " ", re.sub(r"['’`]", "", title)).split())


def _year(movie: dict) -> int | None:
    date = movie.get("release_date") or ""
    return int(date[:4]) if date[:4].isdigit() else None


def as_lookup(d: dict) -> dict:
    """TMDB movie details -> the fields the app reads, named as in a Radarr lookup result (see the top)."""
    images = [{"coverType": kind, "remoteUrl": f"{IMAGES}/{size}{d[key]}"}
              for kind, key, size in (("poster", "poster_path", "w500"), ("fanart", "backdrop_path", "w1280")) if d.get(key)]
    return {
        "title": d.get("title") or d.get("original_title") or "", "originalTitle": d.get("original_title"),
        "year": _year(d), "tmdbId": d["id"], "imdbId": d.get("imdb_id") or None, "overview": d.get("overview"),
        "runtime": d.get("runtime") or None, "genres": [g["name"] for g in d.get("genres", [])],
        "studio": next((c["name"] for c in d.get("production_companies", [])), None),
        "ratings": {"tmdb": {"value": d.get("vote_average")}}, "images": images,
        "remotePoster": next((i["remoteUrl"] for i in images if i["coverType"] == "poster"), None),
    }


class TmdbError(Exception):
    """A TMDB failure without the request URL, which carries a v3 key."""


SURE = 0.9       # a title this like what was typed: no typo in it
ALIKE = 0.72     # a title less like it is something else
MAX_TRIES = 16   # questions to TMDB per round for one mistyped search


def likeness(item: dict, text: str) -> float:
    names = {item.get(k) for k in ("title", "original_title", "name", "original_name")} - {None}
    return max((SequenceMatcher(None, norm(text), norm(n)).ratio() for n in names), default=0)


def _shorter(text: str) -> list[str]:
    """TMDB finds a word by its beginning, but not a mistyped one: the same text with one word left out, or cut before the
    mistake ('the passanger' -> 'the pass'), longest beginnings first."""
    words = text.split()
    without = [" ".join(words[:i] + words[i + 1:]) for i, w in enumerate(words) if len(words) > 1 and len(w) > 3]
    cuts = [(cut, " ".join(words[:i] + [w[:-cut]] + words[i + 1:])) for i, w in enumerate(words) for cut in range(1, len(w) - 2)]
    return (without + [t for _, t in sorted(cuts, key=lambda c: c[0])])[:MAX_TRIES]


def _other_vowels(text: str) -> list[str]:
    """'passanger' -> 'passenger': the commonest mistake, and short beginnings fit too many titles to show it."""
    spots = [i for i, c in enumerate(text) if c.lower() in "aeiou" and i]
    return [text[:i] + v + text[i + 1:] for v in "eaoiu" for i in reversed(spots) if v != text[i].lower()][:MAX_TRIES]


def typo_proof(search, text: str, found: list[dict]) -> list[dict]:
    """What TMDB found for the text; when none of it is really like the text, also what a mistyped word may have meant,
    the most alike first (of nearly equal ones the better known)."""
    if len(found) >= 10 or len(text) < 4 or any(likeness(m, text) >= SURE for m in found):
        return found
    direct, every = {m["id"] for m in found}, {m["id"]: m for m in found}
    try:
        for tries in (_shorter(text), _other_vowels(text)):
            with ThreadPoolExecutor(6) as pool:
                every |= {m["id"]: m for hits in pool.map(search, tries) for m in hits}
            if any(likeness(m, text) >= SURE for m in every.values()):
                break
    except TmdbError:  # what was found so far is still an answer
        pass
    scored = [(likeness(m, text), m) for m in every.values()]
    rank = lambda s, m: s + 0.03 * math.log10(1 + (m.get("popularity") or 0))
    return [m for s, m in sorted(scored, key=lambda e: -rank(*e)) if s >= ALIKE or m["id"] in direct][:20]


class TmdbMovies:
    kind = MOVIE

    def __init__(self, client: Tmdb, language: str = ""):
        self.client = client
        # the release name may use the translated or the English title
        self.languages = [language, "en"] if language else ["en"]

    def wants(self, release_name: str) -> bool:
        return True

    def parse_title(self, release_name: str) -> str | None:
        found = name_and_year(release_name)
        return f"{found[0]} {found[1]}" if found else None

    def lookup(self, term: str) -> list[dict]:
        """'imdb:tt…' or 'Title 2011' -> [the movie] or []."""
        tmdb_id = self._by_imdb(term[5:]) if term.startswith("imdb:") else self._by_name(term)
        found = self.by_id(tmdb_id) if tmdb_id else None
        return [found] if found else []

    def by_id(self, tmdb_id: int) -> dict | None:
        details = self._get(f"/movie/{tmdb_id}", language="en-US")
        return as_lookup(details) if details else None

    def search(self, text: str) -> list[dict]:
        """What the user typed -> movies, in TMDB's order, with titles in the chosen language. A year at the end
        narrows the search, unless it is part of the title ('Blade Runner 2049')."""
        found = self._typed(text, "primary_release_year")
        return [{"tmdb_id": m["id"], "title": m.get("title") or m.get("original_title") or "", "year": _year(m),
                 "original": m.get("original_title"), "overview": m.get("overview"),
                 "poster": f"{IMAGES}/w500{m['poster_path']}" if m.get("poster_path") else None} for m in found]

    def _typed(self, text: str, year_param: str) -> list[dict]:
        text, language = " ".join(text.split()), self.languages[0]
        name, _, year = text.rpartition(" ")
        if name and re.fullmatch(r"(19|20)\d{2}", year):
            in_year = lambda t: self._search(t, language, **{year_param: year})
            found = in_year(name) or self._search(text, language)
            if found or (found := typo_proof(in_year, name, [])):
                return found
        else:
            found = self._search(text, language)
        return typo_proof(lambda t: self._search(t, language), text, found)

    def names(self, tmdb_id: int) -> set[str]:
        """The movie's titles a release may carry: English, translated, original."""
        out = set()
        for language in self.languages:
            d = self._get(f"/movie/{tmdb_id}", language=language)
            out |= {d.get("title"), d.get("original_title")}
        return out - {None, ""}

    def _get(self, path: str, **params) -> dict:
        try:
            return self.client.get(path, **params)
        except httpx.HTTPError as e:
            raise TmdbError(f"TMDB: {why(e)}") from None

    def _search(self, query: str, language: str, **params) -> list[dict]:
        return self._get("/search/movie", query=query, language=language, **params).get("results", [])

    def _by_imdb(self, imdb: str) -> int | None:
        found = self._get(f"/find/{imdb}", external_source="imdb_id").get("movie_results")
        return found[0]["id"] if found else None

    def _by_name(self, term: str) -> int | None:
        """The movie whose title equals the name, released that year (or one off: festival vs. cinema date).
        Anything looser is a guess, and a wrong poster is worse than a missing one."""
        name, _, year = term.rpartition(" ")
        if not name or not year.isdigit():
            return None
        wanted, year = norm(name), int(year)
        for language in self.languages:
            hits = [m for m in self._search(name, language)
                    if wanted and wanted in (norm(m.get("title")), norm(m.get("original_title")))
                    and abs((_year(m) or 0) - year) <= 1]
            if hits:
                return min(hits, key=lambda m: abs(_year(m) - year))["id"]  # TMDB's order decides between equals
        return None


def belongs(release: dict, imdb: str | None, names: set[str], year: int | None) -> bool:
    """Is this search result the movie? The tracker's IMDb id decides; without one the title and the year."""
    if imdb and imdb_of(release):
        return imdb_of(release) == imdb
    found = name_and_year(release["title"])
    return bool(found and year and norm(found[0]) in {norm(n) for n in names} - {""} and abs(found[1] - year) <= 1)


def find_releases(prowlarr, tmdb_movies: TmdbMovies, title, trackers: dict[int, list[int]]) -> tuple[list[dict], list[int]]:
    """Every release of a movie on these trackers ({indexer id: categories}), and the trackers that failed.
    Asked by IMDb id: that finds the oddly named ones too, and nothing else. A tracker that has none by id
    (or a movie without an id) is asked by title and year."""
    imdb, year = title["imdb"], title["year"]
    by_id = {}
    failed = set()

    def ask(indexer_id: int, query: str) -> list[dict]:
        try:
            return prowlarr.search_movie(query, indexer_id, trackers[indexer_id])
        except Exception as e:  # one dead tracker must not hide the others
            log.warning("movie search failed on indexer %s: %s", indexer_id, e)
            failed.add(indexer_id)
            return []

    def keep(results, names=frozenset()) -> None:
        for r in results:
            if belongs(r, imdb, names, year):
                by_id.setdefault(r["guid"], r)

    with ThreadPoolExecutor(4) as pool:
        empty = list(trackers)
        if imdb:
            answers = dict(zip(empty, pool.map(lambda i: ask(i, "{ImdbId:%s}" % imdb), empty)))
            for results in answers.values():
                keep(results)
            empty = [i for i, results in answers.items() if not results and i not in failed]
        if empty and year:
            names = tmdb_movies.names(title["ext_id"])
            unique = {norm(n): n for n in names if norm(n)}.values()
            for results in pool.map(lambda job: ask(*job), [(i, f"{for_search(n)} {year}") for i in empty for n in unique]):
                keep(results, names)
    return list(by_id.values()), sorted(failed)
