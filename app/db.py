import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import arr, nfo as nfo_reader
from .arr import ep_codes, resolution_of
from .langs import languages_of
from .nfo import parse as parse_nfo, resolution as nfo_resolution

SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,              -- movie | series
    ext_id      INTEGER NOT NULL,           -- tmdbId (movie) / tvdbId (series; -tmdbId when it has none)
    imdb        TEXT,
    title       TEXT NOT NULL,
    year        INTEGER,
    poster      TEXT,
    overview    TEXT,
    lookup_json TEXT NOT NULL,              -- what TMDB says of it (movies.as_lookup, shows.as_lookup)
    status      TEXT NOT NULL DEFAULT 'new',-- new | requested (downloading) | have | hidden | waiting
    file_res    INTEGER,                    -- movie: resolution of the file on disk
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
CREATE TABLE IF NOT EXISTS imports (       -- finished downloads put among the movies, or why not
    hash     TEXT PRIMARY KEY,             -- the download client's id
    title_id INTEGER NOT NULL REFERENCES titles(id),
    name     TEXT NOT NULL,
    path     TEXT,                         -- where the movie is; NULL = failed
    res      INTEGER NOT NULL DEFAULT 0,
    size     INTEGER NOT NULL DEFAULT 0,
    error    TEXT,
    at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS grabs (         -- series downloads we started
    hash     TEXT PRIMARY KEY,             -- the download client's id
    title_id INTEGER NOT NULL REFERENCES titles(id),
    guid     TEXT NOT NULL,
    name     TEXT NOT NULL,
    codes    TEXT NOT NULL,                -- the episodes it brings, ',' between them
    at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (      -- episodes put among the series
    hash     TEXT NOT NULL,                -- the download it came from
    code     TEXT NOT NULL,                -- S01E02
    title_id INTEGER NOT NULL REFERENCES titles(id),
    path     TEXT,                         -- NULL = the user has deleted it since: not put back by itself
    res      INTEGER NOT NULL DEFAULT 0,
    at       TEXT NOT NULL,
    PRIMARY KEY (hash, code)
);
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
# Title columns added after the first deploy. A database from before may also have arr_id, missing and queued: unused.
TITLE_COLS = {"file_res": "INTEGER",
              # overview translated by TMDB ('' = it has none) and its language (NULL = not asked yet)
              "overview_tr": "TEXT", "overview_tr_lang": "TEXT",
              # series only, from TMDB: its status ("Returning Series", "Ended", "Canceled", ...), next episode date,
              # last air date, and when it was asked (unix time; NULL = never)
              "tv_status": "TEXT", "tv_next": "TEXT", "tv_last": "TEXT", "tv_checked": "REAL",
              # waiting list (status 'waiting'): only from this tracker ('' = any), download by itself?, when it was last
              # searched for (unix time; NULL = search at the next poll), the newest release seen then (rowid),
              # what fits now, and why it was not downloaded
              "wait_tracker": "TEXT NOT NULL DEFAULT ''", "wait_auto": "INTEGER NOT NULL DEFAULT 1", "wait_checked": "REAL",
              "wait_seen": "INTEGER NOT NULL DEFAULT 0", "wait_found": "TEXT", "wait_note": "TEXT",
              # series: followed since (date; NULL = not followed)
              "followed": "TEXT",
              # what this title may be downloaded in, NULL = as on the settings page ('' = any language)
              "want_res": "INTEGER", "want_lang": "TEXT"}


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
    if "feed" not in cols:  # 1 = was in a tracker's newest list, 0 = only found by a search (not shown among the new ones)
        conn.execute("ALTER TABLE releases ADD COLUMN feed INTEGER NOT NULL DEFAULT 1")
        conn.execute("ALTER TABLE releases ADD COLUMN peers INTEGER")  # how many share it, as of the last search
    if "sent" not in cols:  # 1 = we gave it to the download client
        conn.execute("ALTER TABLE releases ADD COLUMN sent INTEGER NOT NULL DEFAULT 0")
    _read_again(conn)
    if "error" not in {r["name"] for r in conn.execute("PRAGMA table_info(grabs)")}:  # why its episodes could not be put in place
        conn.execute("ALTER TABLE grabs ADD COLUMN error TEXT")
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(titles)")}
    for col, sqltype in TITLE_COLS.items():
        if col not in tcols:
            conn.execute(f"ALTER TABLE titles ADD COLUMN {col} {sqltype}")
    conn.commit()


def _read_again(conn) -> None:
    """Fixes in reading names and NFOs apply to the stored releases too. It takes seconds, so only when that code has
    changed since the last start."""
    code = hashlib.sha256(b"".join(Path(m.__file__).read_bytes() for m in (arr, nfo_reader))).hexdigest()
    row = conn.execute("SELECT value FROM settings WHERE key = 'read_by'").fetchone()
    if row and json.loads(row[0]) == code:
        return
    for guid, name, nfo, *stored in conn.execute("SELECT guid, name, nfo, resolution, episodes FROM releases").fetchall():
        now_read = [resolution(name, nfo), DERIVED["episodes"][1](name)]
        if now_read != stored:
            conn.execute("UPDATE releases SET resolution = ?, episodes = ? WHERE guid = ?", (*now_read, guid))
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('read_by', ?)", (json.dumps(code),))


def has_release(conn, guid: str) -> bool:
    return conn.execute("SELECT 1 FROM releases WHERE guid = ?", (guid,)).fetchone() is not None


def title_by_imdb(conn, kind: str, imdb: str):
    return conn.execute("SELECT * FROM titles WHERE kind = ? AND imdb = ?", (kind, imdb)).fetchone()


def upsert_title(conn, kind: str, item: dict, in_library: bool) -> int:
    ext_id = item["tmdbId"] if kind == "movie" else item["tvdbId"]
    ts = now()
    if kind == "series" and item.get("tmdbId"):  # stored before TMDB knew its TVDB id
        row = conn.execute("SELECT id FROM titles WHERE kind = 'series' AND ext_id = ?", (-item["tmdbId"],)).fetchone()
        if row:
            touch_title(conn, row[0])
            return row[0]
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


def in_feed(conn, guid: str) -> None:
    """A release first stored by a search has now shown up among the newest ones."""
    conn.execute("UPDATE releases SET feed = 1 WHERE guid = ? AND feed = 0", (guid,))


def add_found(conn, release: dict, title_id: int) -> None:
    """Store a search result, or refresh the one we have."""
    if not has_release(conn, release["guid"]):
        add_release(conn, release, title_id)
        conn.execute("UPDATE releases SET feed = 0 WHERE guid = ?", (release["guid"],))
    conn.execute("UPDATE releases SET peers = ?, title_id = COALESCE(title_id, ?) WHERE guid = ?",
                 (release.get("seeders"), title_id, release["guid"]))


def set_sent(conn, title_id: int, guid: str) -> None:
    conn.execute("UPDATE releases SET sent = 1 WHERE guid = ?", (guid,))
    set_status(conn, title_id, "requested")


def forget_download(conn, title_id: int) -> None:
    """Its download is gone from the client: the movie can be requested again (unless an earlier one is in place)."""
    conn.execute("UPDATE releases SET sent = 0 WHERE title_id = ? AND NOT EXISTS (SELECT 1 FROM imports i WHERE i.title_id = releases.title_id "
                 "AND i.path IS NOT NULL AND substr(releases.name, 1, length(i.name)) = i.name)", (title_id,))
    conn.execute("DELETE FROM imports WHERE title_id = ? AND path IS NULL", (title_id,))
    set_status(conn, title_id, "have" if imports_of(conn, title_id) else "new")


def wait_for(conn, title_id: int, tracker: str, checked: float | None) -> None:
    """Put a movie on the waiting list, or change what it waits for."""
    conn.execute("UPDATE titles SET wait_auto = 1 WHERE id = ? AND status != 'waiting'", (title_id,))
    conn.execute("UPDATE titles SET status = 'waiting', wait_tracker = ? WHERE id = ?", (tracker, title_id))
    waited(conn, title_id, checked, None, None)


def waited(conn, title_id: int, checked: float | None, found: str | None, note: str | None) -> None:
    """A waiting movie was searched for."""
    conn.execute("UPDATE titles SET wait_checked = ?, wait_found = ?, wait_note = ?, wait_seen = "
                 "(SELECT COALESCE(MAX(rowid), 0) FROM releases WHERE title_id = titles.id) WHERE id = ?",
                 (checked, found, note, title_id))
    conn.commit()


def releases_since(conn, title_id: int, rowid: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM releases WHERE title_id = ? AND rowid > ?", (title_id, rowid))]


def imports_of(conn, title_id: int) -> list[dict]:
    """The movie files we put in place, best first."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM imports WHERE title_id = ? AND path IS NOT NULL ORDER BY res DESC, at DESC", (title_id,))]


def movie_deleted(conn, title_id: int, paths, hashes, res: int | None, coming: bool) -> None:
    """The user deleted these files, and took these downloads out of the client. `res`: of the best version that is left (None =
    none is); coming: another download of it is still running. A download that stays keeps its row, or it would be put back."""
    for item in hashes:
        row = conn.execute("SELECT name FROM imports WHERE hash = ?", (item["hash"],)).fetchone()
        conn.execute("UPDATE releases SET sent = 0 WHERE title_id = ? AND substr(name, 1, length(?)) = ?",
                     (title_id, *[row["name"] if row else item["name"]] * 2))
        conn.execute("DELETE FROM imports WHERE hash = ?", (item["hash"],))
    for path in paths:
        conn.execute("UPDATE imports SET path = NULL, error = '' WHERE title_id = ? AND path = ?", (title_id, path))
    conn.execute("UPDATE titles SET file_res = ?, status = CASE WHEN status = 'hidden' THEN status WHEN ? THEN 'requested' WHEN ? THEN 'have' ELSE 'new' END "
                 "WHERE id = ?", (res, coming, res is not None, title_id))
    conn.commit()


def import_records(conn, title_id: int) -> list[dict]:
    """Every finished download of a movie, also what was deleted since or could not be put in place (path NULL)."""
    return [dict(r) for r in conn.execute("SELECT name, path FROM imports WHERE title_id = ?", (title_id,))]


def sync_media(conn, on_disk: dict[int, int], is_file) -> None:
    """Movies follow what Jellyfin has ({tmdbId: resolution}). One we have just put in place counts too, while its file
    exists: Jellyfin needs a moment. A running request keeps its status, and so does a waiting one until it is there."""
    for t in conn.execute("SELECT id, ext_id, status FROM titles WHERE kind = 'movie' AND status IN ('new', 'have', 'requested', 'waiting')").fetchall():
        res = on_disk.get(t["ext_id"])
        if res is None:
            ours = imports_of(conn, t["id"])
            for gone in [f for f in ours if not is_file(f["path"])]:
                # the row stays, or the still shared download would be put back 20 seconds after the user deleted the movie
                conn.execute("UPDATE imports SET path = NULL, error = '' WHERE hash = ?", (gone["hash"],))
            res = next((f["res"] for f in ours if is_file(f["path"])), None)
        keep = t["status"] == "requested" or (t["status"] == "waiting" and res is None)
        status = t["status"] if keep else "new" if res is None else "have"
        conn.execute("UPDATE titles SET status = ?, file_res = ? WHERE id = ?", (status, res, t["id"]))
    conn.commit()


def sync_shows(conn, on_disk: set[int], is_file) -> None:
    """Series follow the players too: `have` = at least one episode is on the disk (TMDB ids), or one we have put there."""
    for path in {r[0] for r in conn.execute("SELECT path FROM episodes WHERE path IS NOT NULL")}:
        if not is_file(path):
            conn.execute("UPDATE episodes SET path = NULL WHERE path = ?", (path,))
    ours = {r[0] for r in conn.execute("SELECT title_id FROM episodes WHERE path IS NOT NULL")}
    for t in conn.execute("SELECT id, status, lookup_json FROM titles WHERE kind = 'series' AND status IN ('new', 'have')").fetchall():
        status = "have" if t["id"] in ours or json.loads(t["lookup_json"]).get("tmdbId") in on_disk else "new"
        if status != t["status"]:
            conn.execute("UPDATE titles SET status = ? WHERE id = ?", (status, t["id"]))
    conn.commit()


def series_by_tmdb(conn) -> dict[int, sqlite3.Row]:
    """TMDB id -> {id, status}: series rows are keyed by the TVDB id."""
    return {r["tmdb"]: r for r in conn.execute(
        "SELECT id, status, json_extract(lookup_json, '$.tmdbId') AS tmdb FROM titles WHERE kind = 'series'") if r["tmdb"]}


def follow(conn, title_id: int, on: bool) -> None:
    """Followed from today: only episodes aired after this will be fetched by themselves."""
    conn.execute("UPDATE titles SET followed = CASE WHEN ? THEN COALESCE(followed, ?) END WHERE id = ? AND kind = 'series'",
                 (on, now()[:10], title_id))
    conn.commit()


def add_grab(conn, title_id: int, item: str, rel: dict, codes) -> None:
    """A series release was given to the download client; a second time (other episodes of the same pack) the codes add up."""
    old = conn.execute("SELECT codes FROM grabs WHERE hash = ?", (item,)).fetchone()
    codes = sorted(set(codes) | set(old[0].split(",") if old and old[0] else ()))
    conn.execute("INSERT OR REPLACE INTO grabs (hash, title_id, guid, name, codes, at) VALUES (?, ?, ?, ?, ?, ?)",
                 (item, title_id, rel["guid"], rel["name"], ",".join(codes), now()))
    conn.execute("DELETE FROM episodes WHERE hash = ? AND path IS NULL", (item,))  # asked for again: put it back
    follow(conn, title_id, True)
    set_sent(conn, title_id, rel["guid"])


def grabs_of(conn, title_id: int) -> list[dict]:
    return [dict(r, codes=[c for c in r["codes"].split(",") if c]) for r in
            conn.execute("SELECT * FROM grabs WHERE title_id = ? ORDER BY at", (title_id,))]


def coming(conn, title_id: int) -> list[dict]:
    """The downloads that still have an episode to put in place, with only those codes; one of unknown content counts until
    something came of it."""
    out = []
    for g in grabs_of(conn, title_id):
        there = {r[0] for r in conn.execute("SELECT code FROM episodes WHERE hash = ?", (g["hash"],))}
        left = [c for c in g["codes"] if c not in there]
        if left or g["error"] or not (g["codes"] or there):
            out.append(dict(g, codes=left))
    return out


def own_episodes(conn, title_id: int) -> dict[str, int]:
    """{code: resolution} of the episodes we have put in place."""
    return dict(conn.execute("SELECT code, MAX(res) FROM episodes WHERE title_id = ? AND path IS NOT NULL GROUP BY code", (title_id,)).fetchall())


def add_episodes(conn, title_id: int, item: str, codes, path: str, res: int) -> None:
    conn.executemany("INSERT OR IGNORE INTO episodes (hash, code, title_id, path, res, at) VALUES (?, ?, ?, ?, ?, ?)",
                     [(item, c, title_id, path, res, now()) for c in codes])
    conn.commit()


def grab_done(conn, item: str, error: str | None) -> None:
    """A download is complete: what it did not bring is missing again, unless there is a reason to show."""
    if error is None:
        conn.execute("UPDATE grabs SET codes = (SELECT COALESCE(GROUP_CONCAT(code), '') FROM (SELECT code FROM episodes WHERE hash = ? ORDER BY code)) "
                     "WHERE hash = ?", (item, item))
    conn.execute("UPDATE grabs SET error = ? WHERE hash = ?", (error, item))
    conn.commit()


def settled(conn, title_id: int) -> set[str]:
    """Episodes that are not to be fetched by themselves any more: they came once, or the user took their download away."""
    return {r[0] for r in conn.execute("SELECT code FROM episodes WHERE title_id = ?", (title_id,))}


def own_paths(conn, title_id: int) -> list[tuple[str, str]]:
    """(path, code) of the episodes we have put in place."""
    return [tuple(r) for r in conn.execute("SELECT path, code FROM episodes WHERE title_id = ? AND path IS NOT NULL", (title_id,))]


def episodes_deleted(conn, title_id: int, codes, paths, hashes) -> None:
    """The user deleted these files and took these downloads out of the client. The codes stay noted, also of files that were
    not ours, so following does not fetch them again."""
    conn.executemany("UPDATE episodes SET path = NULL WHERE title_id = ? AND path = ?", [(title_id, p) for p in paths])
    conn.executemany("INSERT OR IGNORE INTO episodes (hash, code, title_id, at) VALUES (?, ?, ?, ?)",
                     [(f"deleted:{title_id}", c, title_id, now()) for c in codes])
    forget_grabs(conn, {r[0] for r in conn.execute("SELECT hash FROM grabs")} - set(hashes))
    settle_shows(conn)


def fresh_offers(conn, title_id: int, since: str) -> list[dict]:
    """Releases of a series that came up among the newest ones since that day."""
    return [dict(r) for r in conn.execute("SELECT episodes, resolution, langs, indexer FROM releases WHERE title_id = ? AND feed = 1 "
                                          "AND published >= ? AND episodes != ''", (title_id, since))]


def arrived(conn, limit: int = 20) -> list[dict]:
    """The last episodes put in place: one row for each series and day."""
    rows = conn.execute("SELECT e.title_id, t.title, substr(e.at, 1, 10) AS day, GROUP_CONCAT(DISTINCT e.code) AS codes, MAX(e.res) AS res "
                        "FROM episodes e JOIN titles t ON t.id = e.title_id WHERE e.path IS NOT NULL "
                        "GROUP BY e.title_id, day ORDER BY MAX(e.at) DESC LIMIT ?", (limit,))
    return [dict(r, codes=sorted(r["codes"].split(","))) for r in rows]


def forget_grabs(conn, known) -> None:
    """Series downloads that are gone from the client: their episodes can be asked for again, but do not come by themselves."""
    for g in conn.execute("SELECT hash, title_id, guid FROM grabs").fetchall():
        if g["hash"] not in known:
            left = next((c["codes"] for c in coming(conn, g["title_id"]) if c["hash"] == g["hash"]), [])
            conn.executemany("INSERT OR IGNORE INTO episodes (hash, code, title_id, at) VALUES (?, ?, ?, ?)",
                             [(g["hash"], c, g["title_id"], now()) for c in left])
            conn.execute("DELETE FROM grabs WHERE hash = ?", (g["hash"],))
            conn.execute("UPDATE releases SET sent = 0 WHERE guid = ?", (g["guid"],))
    conn.execute("UPDATE titles SET status = 'new' WHERE kind = 'series' AND status = 'requested' "
                 "AND id NOT IN (SELECT title_id FROM grabs)")
    conn.commit()


def settle_shows(conn) -> None:
    """A requested series with nothing left to wait for is in the library (or, when all of it is gone, new again)."""
    for (tid,) in conn.execute("SELECT id FROM titles WHERE kind = 'series' AND status = 'requested'").fetchall():
        if not coming(conn, tid):
            conn.execute("UPDATE titles SET status = ? WHERE id = ?", ("have" if own_episodes(conn, tid) else "new", tid))
    conn.commit()


def put_back(conn, title_id: int) -> bool:
    """Was a movie of ours deleted from the library? Then forget that, so its download is put in place again."""
    return conn.execute("DELETE FROM imports WHERE title_id = ? AND path IS NULL AND error = ''", (title_id,)).rowcount > 0


def import_error(conn, title_id: int) -> str:
    row = conn.execute("SELECT error FROM imports WHERE title_id = ? AND path IS NULL ORDER BY at DESC LIMIT 1", (title_id,)).fetchone()
    return row[0] if row else ""


def sent_resolution(conn, title_id: int, name: str) -> int:
    """Resolution of a download: that of the release we sent (its NFO counts), else what the name says."""
    rows = conn.execute("SELECT name, resolution FROM releases WHERE title_id = ? AND sent = 1", (title_id,)).fetchall()
    known = [r["resolution"] for r in rows if r["name"].startswith(name)] or ([rows[0]["resolution"]] if len(rows) == 1 else [])
    return (known and known[0]) or resolution_of(name)


def add_import(conn, title_id: int, item: dict, path: str | None, res: int, size: int, error: str | None) -> None:
    conn.execute("INSERT OR REPLACE INTO imports (hash, title_id, name, path, res, size, error, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (item["hash"], title_id, item["name"], path, res, size, error, now()))
    if path:
        conn.execute("UPDATE titles SET status = 'have', file_res = ? WHERE id = ?", (imports_of(conn, title_id)[0]["res"], title_id))
    conn.commit()


def set_status(conn, title_id: int, status: str) -> None:
    conn.execute("UPDATE titles SET status = ? WHERE id = ?", (status, title_id))
    conn.commit()


def get_title(conn, title_id: int):
    return conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()


def query_titles(conn, min_res: int, kind: str | None = None, statuses=None,
                 title_id: int | None = None, tracker: str | None = None, language: str = "",
                 limit: int = 300, any_release: bool = False,
                 followed: bool = False) -> list[dict]:
    """Titles with at least one qualifying release (>= min_res, from `tracker`, in `language` unless ''),
    or with title_id: that one title even without such a release (then latest/best are None).
    any_release: no release is needed and none is filtered (movies found by a search, not in the new lists).
    followed: only followed series.
    A series is listed only by releases that mark a season or episode: older versions stored matches and daily shows too.
    Newest upload first. latest/best are computed over qualifying releases only."""
    if any_release:
        min_res, language, tracker = 0, "", None
    on, args = "r.title_id = t.id AND r.resolution >= ?", [min_res]
    if language:
        on += " AND r.langs LIKE ?"
        args.append(f"%,{language},%")
    if tracker:
        on += " AND r.indexer = ?"
        args.append(tracker)
    if title_id is None and not any_release:
        on += " AND r.feed = 1 AND (t.kind = 'movie' OR r.episodes != '')"
    # one title by id: also without a qualifying release (library-only titles); lists: only with one
    join = "LEFT JOIN" if title_id is not None or any_release else "JOIN"
    sql = ("SELECT t.*, MAX(r.published) AS latest, MAX(r.resolution) AS best, "
           "GROUP_CONCAT(DISTINCT r.indexer) AS indexers "
           f"FROM titles t {join} releases r ON {on} WHERE 1=1")
    if kind:
        sql += " AND t.kind = ?"
        args.append(kind)
    if statuses:
        sql += f" AND t.status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    if followed:
        sql += " AND t.followed IS NOT NULL"
    if title_id is not None:
        sql += " AND t.id = ?"
        args.append(title_id)
    sql += " GROUP BY t.id ORDER BY latest DESC LIMIT ?"
    args.append(limit)
    return [_enrich(dict(r)) for r in conn.execute(sql, args)]


def releases_of(conn, title_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT guid, indexer, name, published, size, info_url, resolution, langs, episodes, nfo, peers, sent FROM releases "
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
        f"WHERE r.nfo IS NULL AND r.feed = 1 AND t.status != 'hidden' AND lower(r.indexer) IN ({','.join('?' * len(names))}) "
        "ORDER BY r.published DESC LIMIT ?", (*names, limit)).fetchall()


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
    """Display fields pulled from the stored lookup object."""
    item = json.loads(t.pop("lookup_json"))
    images = {i["coverType"]: i.get("remoteUrl") for i in item.get("images", [])}
    ratings = item.get("ratings") or {}
    rating = (ratings.get("imdb") or ratings.get("tmdb") or {}).get("value") or ratings.get("value")
    t.update(
        tmdb_id=item.get("tmdbId"),
        fanart=images.get("fanart"),
        genres=item.get("genres", []),
        runtime=item.get("runtime"),
        rating=round(rating, 1) if rating else None,
        studio=item.get("network") or item.get("studio"),
        seasons=len([s for s in item.get("seasons", []) if s.get("seasonNumber")]) or None,
        ago=ago(t.get("latest")),
    )
    t["overview"] = t.pop("overview_tr", None) or t.get("overview")
    t["trackers"] = sorted(filter(None, (t.pop("indexers", None) or "").split(",")), key=str.lower)
    t["new_eps"] = []  # filled by main.add_news for the followed series
    t["run"] = series_run(t) if t.get("kind") == "series" else None
    t["name"] = display_name(t.get("title") or "", t.get("year"))
    return t


def display_name(title: str, year) -> str:
    """The title without a trailing "(2015)" that only repeats the year shown next to it: some sources add the
    year to tell same-named series apart ("The Messengers (2015)")."""
    return title[:-len(f" ({year})")] if year and title.endswith(f" ({year})") else title


MONTHS = ("jan.", "febr.", "márc.", "ápr.", "máj.", "jún.", "júl.", "aug.", "szept.", "okt.", "nov.", "dec.")


def hu_date(iso: str | None) -> str:
    """'2027-01-12…' -> '2027. jan. 12.'"""
    if not iso or len(iso) < 10:
        return ""
    y, m, d = iso[:4], int(iso[5:7]), int(iso[8:10])
    return f"{y}. {MONTHS[m - 1]} {d}."


def series_run(t: dict) -> dict | None:
    """Is the series going on, as TMDB says? {"cls", "label", "detail"} for the detail page and the card."""
    status, nxt, last = t.get("tv_status"), t.get("tv_next"), t.get("tv_last")
    year = (last or "")[:4]
    if status == "Returning Series":
        return {"cls": "on", "label": "Folytatódik",
                "detail": f"következő rész: {hu_date(nxt)}" if nxt else "új rész még nincs bejelentve"}
    if status == "Ended":
        return {"cls": "end", "label": "Befejeződött", "detail": year}
    if status == "Canceled":
        return {"cls": "cancel", "label": "Elkaszálták",
                "detail": f"{year} óta nincs folytatás" if year else ""}
    if status in ("In Production", "Planned", "Pilot"):
        return {"cls": "soon", "label": "Készül",
                "detail": f"első rész: {hu_date(nxt)}" if nxt else ""}
    return None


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
