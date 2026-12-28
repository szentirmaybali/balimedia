import json
import os
import sqlite3
from datetime import datetime, timezone

from .arr import ep_codes, resolution_of
from .langs import languages_of
from .nfo import parse as parse_nfo, resolution as nfo_resolution

SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,              -- movie | series
    ext_id      INTEGER NOT NULL,           -- tmdbId (movie) / tvdbId (series)
    imdb        TEXT,
    title       TEXT NOT NULL,
    year        INTEGER,
    poster      TEXT,
    overview    TEXT,
    lookup_json TEXT NOT NULL,              -- Radarr/Sonarr lookup object, needed to add it
    status      TEXT NOT NULL DEFAULT 'new',-- new | requested (in library, no file yet) | have | hidden
    arr_id      INTEGER,                    -- id in Radarr/Sonarr when in the library
    file_res    INTEGER,                    -- movie: resolution of the file on disk
    missing     TEXT NOT NULL DEFAULT '[]', -- series: JSON episode codes monitored, without file, not queued
    queued      TEXT NOT NULL DEFAULT '[]', -- series: JSON episode codes downloading right now
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    UNIQUE (kind, ext_id)
);
CREATE TABLE IF NOT EXISTS releases (
    guid       TEXT PRIMARY KEY,
    indexer    TEXT NOT NULL,
    name       TEXT NOT NULL,
    published  TEXT,
    size       INTEGER,
    info_url   TEXT,
    resolution INTEGER NOT NULL DEFAULT 0,   -- 2160 | 1080 | 720 | 480 | 0 = unknown
    langs      TEXT NOT NULL DEFAULT '',     -- language codes tagged in the name, as ",hu,de,"
    episodes   TEXT NOT NULL DEFAULT '',     -- series: ep_codes joined by ',' (S04E05 / S04 pack)
    title_id   INTEGER REFERENCES titles(id) -- NULL = could not be matched
);
CREATE INDEX IF NOT EXISTS releases_title ON releases(title_id);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL                       -- JSON
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Release columns derived from the name: column -> (sql type, function). Backfilled on first start.
DERIVED = {
    "resolution": ("INTEGER NOT NULL DEFAULT 0", resolution_of),
    "langs": ("TEXT NOT NULL DEFAULT ''", lambda name: f",{','.join(languages_of(name))},"),
    "episodes": ("TEXT NOT NULL DEFAULT ''", lambda name: ",".join(ep_codes(name))),
}
# Title columns added after the first deploy, filled by the next library sync
TITLE_COLS = {"arr_id": "INTEGER", "file_res": "INTEGER",
              "missing": "TEXT NOT NULL DEFAULT '[]'", "queued": "TEXT NOT NULL DEFAULT '[]'",
              # overview translated by TMDB ('' = it has none) and its language (NULL = not asked yet)
              "overview_tr": "TEXT", "overview_tr_lang": "TEXT",
              # series only, from TMDB: its status ("Returning Series", "Ended", "Canceled", ...), next episode date,
              # last air date, and when it was asked (unix time; NULL = never)
              "tv_status": "TEXT", "tv_next": "TEXT", "tv_last": "TEXT", "tv_checked": "REAL"}


def _migrate(conn) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(releases)")}
    for col, (sqltype, fn) in DERIVED.items():
        if col in cols:
            continue
        conn.execute(f"ALTER TABLE releases ADD COLUMN {col} {sqltype}")
        for guid, name in conn.execute("SELECT guid, name FROM releases").fetchall():
            conn.execute(f"UPDATE releases SET {col} = ? WHERE guid = ?", (fn(name), guid))
    if "nfo" not in cols:  # the release's NFO text from the tracker: NULL = not fetched yet, '' = it has none
        conn.execute("ALTER TABLE releases ADD COLUMN nfo TEXT")
    for guid, name, nfo, res in conn.execute("SELECT guid, name, nfo, resolution FROM releases").fetchall():
        best = resolution(name, nfo)  # every start: name-reading or NFO-reading fixes apply to stored releases
        if best != res:
            conn.execute("UPDATE releases SET resolution = ? WHERE guid = ?", (best, guid))
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(titles)")}
    for col, sqltype in TITLE_COLS.items():
        if col not in tcols:
            conn.execute(f"ALTER TABLE titles ADD COLUMN {col} {sqltype}")
    conn.commit()


def has_release(conn, guid: str) -> bool:
    return conn.execute("SELECT 1 FROM releases WHERE guid = ?", (guid,)).fetchone() is not None


def title_by_imdb(conn, kind: str, imdb: str):
    return conn.execute("SELECT * FROM titles WHERE kind = ? AND imdb = ?", (kind, imdb)).fetchone()


def upsert_title(conn, kind: str, item: dict, in_library: bool) -> int:
    ext_id = item["tmdbId"] if kind == "movie" else item["tvdbId"]
    ts = now()
    conn.execute(
        """INSERT INTO titles (kind, ext_id, imdb, title, year, poster, overview, lookup_json,
                               status, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (kind, ext_id) DO UPDATE SET last_seen = excluded.last_seen""",
        (kind, ext_id, item.get("imdbId"), item["title"], item.get("year"), item.get("remotePoster"),
         item.get("overview"), json.dumps(item), "have" if in_library else "new", ts, ts),
    )
    return conn.execute("SELECT id FROM titles WHERE kind = ? AND ext_id = ?", (kind, ext_id)).fetchone()[0]


def touch_title(conn, title_id: int) -> None:
    conn.execute("UPDATE titles SET last_seen = ? WHERE id = ?", (now(), title_id))


def add_release(conn, release: dict, title_id: int | None) -> None:
    conn.execute(
        f"INSERT OR IGNORE INTO releases (guid, indexer, name, published, size, info_url, title_id, "
        f"{', '.join(DERIVED)}) VALUES (?, ?, ?, ?, ?, ?, ?{', ?' * len(DERIVED)})",
        (release["guid"], release.get("indexer", ""), release["title"], release.get("publishDate"),
         release.get("size"), release.get("infoUrl"), title_id,
         *(fn(release["title"]) for _, fn in DERIVED.values())),
    )


def library_titles(conn, kind: str) -> list:
    """Titles the library sync must look at (hidden ones keep their status)."""
    return conn.execute("SELECT * FROM titles WHERE kind = ? AND status != 'hidden'", (kind,)).fetchall()


def set_library_state(conn, title_id: int, status: str, arr_id=None, file_res=None,
                      missing=(), queued=()) -> None:
    conn.execute(
        "UPDATE titles SET status = ?, arr_id = ?, file_res = ?, missing = ?, queued = ? WHERE id = ?",
        (status, arr_id, file_res, json.dumps(sorted(missing)), json.dumps(sorted(queued)), title_id),
    )


def set_status(conn, title_id: int, status: str) -> None:
    conn.execute("UPDATE titles SET status = ? WHERE id = ?", (status, title_id))
    conn.commit()


def get_title(conn, title_id: int):
    return conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()


def query_titles(conn, min_res: int, kind: str | None = None, statuses=None,
                 title_id: int | None = None, tracker: str | None = None, language: str = "",
                 limit: int = 300) -> list[dict]:
    """Titles with at least one qualifying release (>= min_res, from `tracker`, in `language` unless ''),
    or with title_id: that one title even without such a release (then latest/best are None).
    Newest upload first. latest/best are computed over qualifying releases only."""
    on, args = "r.title_id = t.id AND r.resolution >= ?", [min_res]
    if language:
        on += " AND r.langs LIKE ?"
        args.append(f"%,{language},%")
    if tracker:
        on += " AND r.indexer = ?"
        args.append(tracker)
    # one title by id: also without a qualifying release (library-only titles); lists: only with one
    join = "LEFT JOIN" if title_id is not None else "JOIN"
    sql = ("SELECT t.*, MAX(r.published) AS latest, MAX(r.resolution) AS best, "
           "GROUP_CONCAT(r.episodes) AS ep_codes, GROUP_CONCAT(DISTINCT r.indexer) AS indexers "
           f"FROM titles t {join} releases r ON {on} WHERE 1=1")
    if kind:
        sql += " AND t.kind = ?"
        args.append(kind)
    if statuses:
        sql += f" AND t.status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    if title_id is not None:
        sql += " AND t.id = ?"
        args.append(title_id)
    sql += " GROUP BY t.id ORDER BY latest DESC LIMIT ?"
    args.append(limit)
    return [_enrich(dict(r)) for r in conn.execute(sql, args)]


def releases_of(conn, title_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT guid, indexer, name, published, size, info_url, resolution, langs, episodes, nfo FROM releases "
        "WHERE title_id = ? ORDER BY published DESC", (title_id,))]


def resolution(name: str, nfo: str | None) -> int:
    """A release's resolution: the NFO's picture size when it gives one (release groups state it exactly),
    otherwise the name's."""
    return (nfo and nfo_resolution(parse_nfo(nfo))) or resolution_of(name)


def add_lang(conn, guid: str, lang: str) -> None:
    """Mark a release as carrying `lang` (its tracker category says so, whatever the name says)."""
    row = conn.execute("SELECT langs FROM releases WHERE guid = ?", (guid,)).fetchone()
    if row is None:
        return
    have = [c for c in row[0].split(",") if c]
    if lang not in have:
        conn.execute("UPDATE releases SET langs = ? WHERE guid = ?", (f",{','.join(have + [lang])},", guid))


def nfo_todo(conn, indexers, limit: int) -> list:
    """Releases whose NFO was never fetched, newest first: of visible titles, from trackers with an NFO page."""
    names = [i.lower() for i in indexers]
    if not names:
        return []
    return conn.execute(
        "SELECT r.guid, r.info_url, r.indexer FROM releases r JOIN titles t ON t.id = r.title_id "
        f"WHERE r.nfo IS NULL AND t.status != 'hidden' AND lower(r.indexer) IN ({','.join('?' * len(names))}) "
        "ORDER BY r.published DESC LIMIT ?", (*names, limit)).fetchall()


def nfo_resolutions(conn, guids) -> dict[str, int]:
    """guid -> resolution, for the given releases whose NFO is stored."""
    guids = [g for g in guids if g]
    if not guids:
        return {}
    return dict(conn.execute(f"SELECT guid, resolution FROM releases WHERE nfo != '' AND guid IN "
                             f"({','.join('?' * len(guids))})", guids).fetchall())


def set_nfo(conn, guid: str, text: str) -> int:
    """Store the NFO and the resolution it implies; returns that resolution."""
    name = conn.execute("SELECT name FROM releases WHERE guid = ?", (guid,)).fetchone()[0]
    res = resolution(name, text)
    conn.execute("UPDATE releases SET nfo = ?, resolution = ? WHERE guid = ?", (text, res, guid))
    conn.commit()
    return res


def trackers(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT indexer FROM releases WHERE indexer != '' ORDER BY indexer COLLATE NOCASE")]


def release(conn, guid: str):
    return conn.execute("SELECT * FROM releases WHERE guid = ?", (guid,)).fetchone()


def _enrich(t: dict) -> dict:
    """Display fields pulled from the stored Radarr/Sonarr lookup object."""
    item = json.loads(t.pop("lookup_json"))
    images = {i["coverType"]: i.get("remoteUrl") for i in item.get("images", [])}
    ratings = item.get("ratings") or {}
    rating = (ratings.get("imdb") or ratings.get("tmdb") or {}).get("value") or ratings.get("value")
    t.update(
        fanart=images.get("fanart"),
        genres=item.get("genres", []),
        runtime=item.get("runtime"),
        rating=round(rating, 1) if rating else None,
        studio=item.get("network") or item.get("studio"),
        seasons=len([s for s in item.get("seasons", []) if s.get("seasonNumber")]) or None,
        ago=ago(t.get("latest")),
    )
    t["overview"] = t.pop("overview_tr", None) or t.get("overview")
    t["missing"] = json.loads(t.get("missing") or "[]")
    t["queued"] = json.loads(t.get("queued") or "[]")
    t["trackers"] = sorted(filter(None, (t.pop("indexers", None) or "").split(",")), key=str.lower)
    t["new_eps"] = new_episodes(t["missing"], (t.pop("ep_codes", None) or "").split(","))
    t["run"] = series_run(t, item) if t.get("kind") == "series" else None
    t["name"] = display_name(t.get("title") or "", t.get("year"))
    return t


def display_name(title: str, year) -> str:
    """The title without a trailing "(2015)" that only repeats the year shown next to it: Sonarr adds the year
    to tell same-named series apart ("The Messengers (2015)")."""
    return title[:-len(f" ({year})")] if year and title.endswith(f" ({year})") else title


MONTHS = ("jan.", "febr.", "márc.", "ápr.", "máj.", "jún.", "júl.", "aug.", "szept.", "okt.", "nov.", "dec.")


def hu_date(iso: str | None) -> str:
    """'2027-01-12…' -> '2027. jan. 12.'"""
    if not iso or len(iso) < 10:
        return ""
    y, m, d = iso[:4], int(iso[5:7]), int(iso[8:10])
    return f"{y}. {MONTHS[m - 1]} {d}."


def series_run(t: dict, item: dict) -> dict | None:
    """Is the series going on? {"cls", "label", "detail", "source"} for the detail page and the card.
    TMDB's status when we have it (it tells a cancelled series from a finished one), else Sonarr's."""
    status, nxt, last = t.get("tv_status"), t.get("tv_next"), t.get("tv_last")
    source = "TMDB"
    if not status:
        status = {"continuing": "Returning Series", "ended": "Ended", "upcoming": "Planned"}.get(item.get("status") or "")
        nxt, last, source = item.get("nextAiring"), item.get("lastAired") or item.get("previousAiring"), "Sonarr"
    if not status:
        return None
    year = (last or "")[:4]
    if status == "Returning Series":
        return {"cls": "on", "label": "Folytatódik", "source": source,
                "detail": f"következő rész: {hu_date(nxt)}" if nxt else "új rész még nincs bejelentve"}
    if status == "Ended":
        return {"cls": "end", "label": "Befejeződött", "source": source, "detail": year}
    if status == "Canceled":
        return {"cls": "cancel", "label": "Elkaszálták", "source": source,
                "detail": f"{year} óta nincs folytatás" if year else ""}
    if status in ("In Production", "Planned", "Pilot"):
        return {"cls": "soon", "label": "Készül", "source": source,
                "detail": f"első rész: {hu_date(nxt)}" if nxt else ""}
    return None


def new_episodes(missing: list[str], codes) -> list[str]:
    """Missing episodes that a qualifying tracker release covers (episode code or its season pack)."""
    have = {c for c in codes if c}
    return [m for m in missing if m in have or m[:3] in have]


def release_state(t: dict, r: dict) -> str:
    """For the detail table: 'get' = worth downloading, 'have' = already covered by the library."""
    if t["status"] not in ("have", "requested") or t.get("arr_id") is None:
        return "get"
    if t["kind"] == "movie":
        return "get" if (t.get("file_res") or 0) < r["resolution"] else "have"
    codes = [c for c in r.get("episodes", "").split(",") if c]
    if not codes:
        return "get"
    if any(m in codes or m[:3] in codes for m in t["missing"]):
        return "get"
    if any(q in codes or q[:3] in codes for q in t["queued"]):
        return "queued"
    return "have"


def ago(iso: str | None) -> str:
    if not iso:
        return ""
    then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    mins = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    if mins < 60:
        return f"{max(mins, 1)} perce"
    if mins < 1440:
        return f"{mins // 60} órája"
    return f"{mins // 1440} napja"
