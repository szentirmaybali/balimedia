"""Poll Prowlarr → match each new release to a movie/series via Radarr/Sonarr lookup (standalone mode: TMDB) → store."""
import logging

from . import db, library
from .arr import DEFAULT_CATS, MOVIE, SERIES, Library, Prowlarr, imdb_of, kind_of

log = logging.getLogger("balimedia.ingest")


def match(lib: Library, release: dict) -> tuple[dict, bool] | None:
    """Return (lookup item, already in library) or None. IMDb id first, parsed title as fallback."""
    imdb = imdb_of(release)
    results = lib.lookup(f"imdb:{imdb}") if imdb else []
    if not results:
        name = lib.parse_title(release["title"])
        results = lib.lookup(name) if name else []
    if not results:
        return None
    item = results[0]
    return item, bool(item.get("id"))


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


def run(conn, prowlarr: Prowlarr, libs: dict[str, Library], indexer_ids, categories: dict | None = None,
        language: str = "", sync_library: bool = True) -> dict:
    """`libs` holds a matcher per kind to follow; a kind without one is not asked for. A matcher may have `wants`:
    a release name it refuses is left out altogether."""
    stats = {"seen": 0, "new": 0, "matched": 0, "unmatched": 0, "skipped": 0, "errors": 0}
    for indexer_id in indexer_ids:
        chosen = (categories or {}).get(str(indexer_id))
        try:
            releases = latest(prowlarr, indexer_id, chosen, tuple(libs))
        except Exception as e:  # one dead indexer must not stop the other
            log.warning("indexer %s failed: %s", indexer_id, e)
            stats["errors"] += 1
            continue
        for rel in releases:
            stats["seen"] += 1
            kind = kind_of(rel)
            lang = native_lang(rel, chosen, language)
            if kind not in libs:
                continue
            if hasattr(libs[kind], "wants") and not libs[kind].wants(rel["title"]):
                stats["skipped"] += 1
                continue
            if db.has_release(conn, rel["guid"]):
                db.in_feed(conn, rel["guid"])
                if lang:  # stored before the categories were marked: fix it while it is still in the feed
                    db.add_lang(conn, rel["guid"], lang)
                continue
            stats["new"] += 1
            title_id = None
            imdb = imdb_of(rel)
            known = db.title_by_imdb(conn, kind, imdb) if imdb else None
            if known:
                title_id = known["id"]
                db.touch_title(conn, title_id)
            else:
                try:
                    found = match(libs[kind], rel)
                except Exception as e:
                    log.warning("lookup failed for %s: %s", rel["title"], e)
                    stats["errors"] += 1
                    continue  # not stored → retried on next poll
                if found:
                    title_id = db.upsert_title(conn, kind, *found)
            stats["matched" if title_id else "unmatched"] += 1
            db.add_release(conn, rel, title_id)
            if lang:
                db.add_lang(conn, rel["guid"], lang)
        conn.commit()

    if sync_library:
        try:
            library.sync(conn, libs)
        except Exception as e:
            log.warning("library sync failed: %s", e)
            stats["errors"] += 1
    conn.commit()
    log.info("poll done: %s", stats)
    return stats
