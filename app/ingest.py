"""Poll Prowlarr → match each new release to a movie/series by TMDB → store."""
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from . import db
from .arr import DEFAULT_CATS, MOVIE, SERIES, Prowlarr, imdb_of, kind_of
from .movies import TmdbMovies

log = logging.getLogger("balimedia.ingest")


def match(lib: TmdbMovies, release: dict) -> dict | None:
    """What TMDB says of the release's title, or None. IMDb id first, the name as fallback."""
    imdb = imdb_of(release)
    results = lib.lookup(f"imdb:{imdb}") if imdb else []
    if not results:
        name = lib.parse_title(release["title"])
        results = lib.lookup(name) if name else []
    return results[0] if results else None


def latest(prowlarr: Prowlarr, indexer_id: int, chosen: dict | None, kinds=(MOVIE, SERIES)) -> list[dict]:
    """Newest movies and newest series of one tracker, one call each, so each gets its own ~15–25 items.
    `chosen` = the tracker's categories from the settings page ({"movie": [...], "series": [...]})."""
    out = {}
    for kind in kinds:
        cats = (chosen or {}).get(kind) or DEFAULT_CATS[kind]
        for rel in prowlarr.latest(indexer_id, cats):
            out.setdefault(rel["guid"], rel)
    return list(out.values())


def native_lang(rel: dict, chosen: dict | None, language: str) -> str | None:
    """`language` when the user marked this tracker's chosen categories as being in it and the release sits in one."""
    if not (chosen and chosen.get("native") and language):
        return None
    picked = set(chosen.get(MOVIE) or []) | set(chosen.get(SERIES) or [])
    return language if picked & {c["id"] for c in rel.get("categories", [])} else None


def run(conn, prowlarr: Prowlarr, libs: dict[str, TmdbMovies], indexer_ids, categories: dict | None = None,
        language: str = "", lock=nullcontext()) -> dict:
    """`libs` holds a matcher per kind to follow; a kind without one is not asked for. A release name the
    matcher does not want is left out altogether. `lock` guards `conn` and is never held while the network is waited
    for: every page needs it too."""
    stats = {"seen": 0, "new": 0, "matched": 0, "unmatched": 0, "skipped": 0, "errors": 0}
    libs, indexer_ids = dict(libs), list(indexer_ids)

    def ask(indexer_id):
        try:
            return latest(prowlarr, indexer_id, (categories or {}).get(str(indexer_id)), tuple(libs))
        except Exception as e:  # one dead indexer must not stop the others
            return e

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(ask, indexer_ids))
    for indexer_id, releases in zip(indexer_ids, answers):
        if isinstance(releases, Exception):
            log.warning("indexer %s failed: %s", indexer_id, releases)
            stats["errors"] += 1
            continue
        chosen, fresh = (categories or {}).get(str(indexer_id)), []
        with lock:
            for rel in releases:
                stats["seen"] += 1
                kind, lang = kind_of(rel), native_lang(rel, chosen, language)
                if kind not in libs:
                    continue
                if not libs[kind].wants(rel["title"]):
                    stats["skipped"] += 1
                elif db.has_release(conn, rel["guid"]):
                    db.in_feed(conn, rel["guid"])
                    if lang:  # stored before the categories were marked: fix it while it is still in the feed
                        db.add_lang(conn, rel["guid"], lang)
                else:
                    fresh.append((rel, kind, lang))
            conn.commit()
        for rel, kind, lang in fresh:
            stats["new"] += 1
            imdb, found = imdb_of(rel), None
            with lock:
                known = db.title_by_imdb(conn, kind, imdb) if imdb else None
            if not known:
                try:
                    found = match(libs[kind], rel)
                except Exception as e:
                    log.warning("lookup failed for %s: %s", rel["title"], e)
                    stats["errors"] += 1
                    continue  # not stored → retried on next poll
            with lock:
                if known:
                    db.touch_title(conn, known["id"])
                title_id = known["id"] if known else db.upsert_title(conn, kind, found, in_library=False) if found else None
                db.add_release(conn, rel, title_id)
                db.in_feed(conn, rel["guid"])  # a search may have stored it meanwhile
                if lang:
                    db.add_lang(conn, rel["guid"], lang)
                conn.commit()
            stats["matched" if title_id else "unmatched"] += 1

    log.info("poll done: %s", stats)
    return stats
