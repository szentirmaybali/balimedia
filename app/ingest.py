"""Poll Prowlarr → match each new release to a movie/series via Radarr/Sonarr lookup → store."""
import logging

from . import db, library
from .arr import Library, Prowlarr, imdb_of, kind_of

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


def run(conn, prowlarr: Prowlarr, libs: dict[str, Library], indexer_ids) -> dict:
    stats = {"seen": 0, "new": 0, "matched": 0, "unmatched": 0, "errors": 0}
    for indexer_id in indexer_ids:
        try:
            releases = prowlarr.latest(indexer_id)
        except Exception as e:  # one dead indexer must not stop the other
            log.warning("indexer %s failed: %s", indexer_id, e)
            stats["errors"] += 1
            continue
        for rel in releases:
            stats["seen"] += 1
            kind = kind_of(rel)
            if kind is None or db.has_release(conn, rel["guid"]):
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
        conn.commit()

    try:
        library.sync(conn, libs)
    except Exception as e:
        log.warning("library sync failed: %s", e)
        stats["errors"] += 1
    conn.commit()
    log.info("poll done: %s", stats)
    return stats
