import hashlib
import hmac
import html
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, config, db, detect, grab, importer, ingest, jellyfin, langs, library, media, movies, nfo, plex, qbit, remover, seasons, shows, tmdb, trackers
from . import arr
from .arr import MOVIE, SERIES, Library, Prowlarr

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("balimedia")

conn = db.connect(config.db_path())
lock = threading.Lock()  # one sqlite connection shared by poller and web
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["short"] = lambda name: cfg.short(name)  # tracker chip on the cards
templates.env.filters["hu_date"] = db.hu_date
templates.env.filters["span"] = shows.span
templates.env.filters["noyear"] = db.display_name  # "The Messengers (2015)" next to its year -> "The Messengers"
STATIC = Path(__file__).parent / "static"
templates.env.globals["css_v"] = int((STATIC / "app.css").stat().st_mtime)  # cache-bust
libs: dict[str, Library] = {}


_play_links: dict[tuple, tuple[float, str]] = {}  # (title id, player) -> (when, link or ''), kept for 10 minutes
players: list = []  # the players that are set up (Jellyfin, Plex); all answer the same questions


def reconfigure() -> None:
    """(Re)build everything that depends on the settings; called at start and after every save."""
    global cfg, prowlarr, session_secret, tmdb_client, players, qbit_client
    with lock:
        cfg = config.load(conn)
        secret = config.get_raw(conn, "session_secret")
        if not secret:
            secret = auth.new_secret()
            config.set_raw(conn, "session_secret", secret)
        seed_pw = os.environ.get("ADMIN_PASSWORD", "")
        if seed_pw and not config.get_raw(conn, "password_hash"):
            config.set_raw(conn, "password_hash", auth.hash_password(seed_pw))
            if os.environ.get("ADMIN_USERNAME", "").strip():
                config.set_raw(conn, "username", os.environ["ADMIN_USERNAME"].strip())
    session_secret = secret
    prowlarr = Prowlarr(cfg.prowlarr_url, cfg.prowlarr_key)
    tmdb_client = tmdb.Tmdb(cfg.tmdb_key) if cfg.tmdb_key else None
    if cfg.standalone:
        new_libs = {MOVIE: movies.TmdbMovies(tmdb_client, cfg.language),
                    SERIES: shows.TmdbShows(tmdb_client, cfg.language)} if tmdb_client else {}
    else:
        new_libs = {MOVIE: Library(MOVIE, cfg.radarr_url, cfg.radarr_key),
                    SERIES: Library(SERIES, cfg.sonarr_url, cfg.sonarr_key)}
    with lock:  # not under a running poll
        libs.clear()
        libs.update(new_libs)
        if cfg.standalone:
            db.forget_arr(conn)
    players = [make(url, key) for make, url, key in ((jellyfin.Jellyfin, cfg.jellyfin_url, cfg.jellyfin_key),
                                                     (plex.Plex, cfg.plex_url, cfg.plex_key)) if url and key]
    qbit_client = qbit.Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_password) if cfg.standalone and cfg.qbit_url and cfg.qbit_password else None
    _play_links.clear()
    templates.env.globals.update(standalone=cfg.standalone, can_download=bool(qbit_client) or not cfg.standalone, players_on=bool(players), min_res=cfg.min_resolution, lang=cfg.language, lang_label=langs.label(cfg.language))


reconfigure()
stop = threading.Event()
wake = threading.Event()  # set to poll now (after a settings save, on shutdown)
VISIBLE = ("new", "waiting", "requested", "have")

IN_LIBRARY = ("have", "requested")

# Grid pages: path -> (heading, kind, statuses, tracker selector?, only series with new episodes?)
PAGES = {
    "episodes": ("Új részek", SERIES, IN_LIBRARY, True, True),
    "movies": ("Filmek", MOVIE, VISIBLE, True, False),
    "series": ("Sorozatok", SERIES, VISIBLE, True, False),
    "requests": ("Letöltésre vár", None, ("requested", "waiting"), False, False),
    "hidden": ("Elrejtve", None, ("hidden",), False, False),
}


_collection: list[dict] = []  # "Saját média", refreshed after every poll


_tracker_news: dict = {"new": [], "gone": []}  # Prowlarr trackers not seen on the settings page yet / watched but gone
templates.env.globals["tracker_news"] = lambda: _tracker_news


def sync_trackers(indexers: list[dict] | None = None, seen: bool = False) -> None:
    """Compare Prowlarr's trackers with the ones already seen: new ones get the banner, a rename carries the
    tracker's label and NFO address over to the new name. seen=True: the user just saved the tracker list."""
    global _tracker_news
    if not cfg.configured:
        return
    if indexers is None:
        try:
            indexers = prowlarr.indexers()
        except Exception as e:
            log.warning("tracker list from Prowlarr failed: %s", e)
            return
    with lock:
        known = config.get_raw(conn, "known_indexers")
        if known is None:  # first run with this check: what the user already set up counts as seen
            known = trackers.first_known(indexers, cfg.indexer_ids, cfg.tracker_short | cfg.nfo_urls)
        found = trackers.changes(known, indexers, cfg.indexer_ids)
        short, urls = dict(cfg.tracker_short), dict(cfg.nfo_urls)
        for iid, old, new in found["renamed"]:
            short, urls = trackers.rename_keys(short, old, new), trackers.rename_keys(urls, old, new)
            known[iid] = new
            log.info("tracker renamed in Prowlarr: %s -> %s (label and NFO address kept)", old, new)
        if found["renamed"]:
            config.save(conn, {"tracker_short": short, "nfo_urls": urls})
        if seen:
            known = {str(i["id"]): i["name"] for i in indexers}
            found["new"] = []
        config.set_raw(conn, "known_indexers", known)
    if found["renamed"]:
        reconfigure()
    _tracker_news = {"new": found["new"], "gone": found["gone"]}


def poll_once() -> dict:
    if not cfg.configured:
        return {"new": 0, "matched": 0}
    sync_trackers()
    gone = set(_tracker_news["gone"])
    with lock:
        known = config.get_raw(conn, "known_indexers") or {}
        ids = [i for i in cfg.indexer_ids if known.get(str(i), f"#{i}") not in gone]  # a deleted tracker is skipped
        stats = ingest.run(conn, prowlarr, libs, ids, cfg.categories, cfg.language,
                           sync_library=not cfg.standalone)
    sync_downloads()
    translate()
    if tmdb_client:
        tmdb.fill_status(conn, lock, tmdb_client)
    refresh_collection()
    return stats


def downloads() -> dict[int, dict]:
    """tmdbId -> download state, for the pages; nothing when the client cannot be asked."""
    if not qbit_client:
        return {}
    try:
        return qbit_client.downloads()
    except qbit.QbitError as e:
        log.warning("download client: %s", e)
        return {}


templates.env.globals["downloads"] = downloads


def show_downloads(title_id: int) -> list[dict]:
    """The downloads of a series that are not in place yet, each with its episodes and state (None = the client does not show it)."""
    if not qbit_client:
        return []
    try:
        known = qbit_client.shows()
    except qbit.QbitError:
        known = {}
    with lock:
        return [dict(g, state=known.get(g["hash"])) for g in db.coming(conn, title_id)]


templates.env.globals["show_downloads"] = show_downloads  # rendered outside `lock`


def sync_downloads() -> None:
    """A requested movie whose download was removed from the client can be requested again."""
    if not qbit_client:
        return
    with _sending:  # not while a series release is being added: it would count as gone
        try:
            known, series = qbit_client.downloads(max_age=0), qbit_client.shows()
        except qbit.QbitError as e:  # not answering is not the same as empty
            log.warning("download client: %s", e)
            return
        with lock:
            db.forget_grabs(conn, series)
    with lock:
        rows = conn.execute("SELECT id, ext_id FROM titles WHERE kind = 'movie' AND status = 'requested'").fetchall()
        for tid, ext_id in rows:
            if ext_id not in known:
                db.forget_download(conn, tid)


IMPORT_EVERY_S = 20
_importing = threading.Lock()


def import_finished() -> int:
    """Put every finished download among the movies. One that failed is left alone until the user asks again."""
    if not qbit_client:
        return 0
    done = 0
    with _importing:
        try:
            items = [i for i in qbit_client.items(max_age=0) if i["done"] and i["hash"]]
        except qbit.QbitError:
            return 0  # the poll logs it
        for item in items:
            with lock:
                t = conn.execute("SELECT id, title, year FROM titles WHERE kind = 'movie' AND ext_id = ?", (item["tmdb"],)).fetchone()
                if t is None or conn.execute("SELECT 1 FROM imports WHERE hash = ?", (item["hash"],)).fetchone():
                    continue
                res = db.sent_resolution(conn, t["id"], item["name"])
            path = error = None
            try:
                path = importer.place(item["path"], cfg.movie_folder, t["title"], t["year"], res)
            except importer.ImportProblem as e:
                error = str(e)
            except OSError as e:
                error = f"fájlhiba: {e.strerror}"
            with lock:
                db.add_import(conn, t["id"], item, path, res, os.path.getsize(path) if path else 0, error)
            log.info("import of %s: %s", item["name"], path or error)
            if path:
                done += 1
                _play_links.clear()
        done += import_episodes()
        for p in players if done else ():
            try:
                p.refresh()
            except Exception as e:  # it finds the movie at its next scan
                log.warning("%s was not told about the new movie: %s", p.label, type(e).__name__)
    return done


_folders_asked = False


def series_folder(t: dict) -> str:
    """What the folder is called where the player already has this series, '' when it has none."""
    global _folders_asked
    if not _folders_asked and any(p.name not in _media_shows for p in players):  # just started: not read yet
        _folders_asked = True
        refresh_media()
    return (on_disk_item(json.loads(t["lookup_json"]).get("tmdbId"), SERIES) or {}).get("folder") or ""


def import_episodes() -> int:
    """Put the finished episodes among the series, each as soon as its file is complete. A download with a problem is left
    alone until the user asks again."""
    done = 0
    for item in list(qbit_client.shows().values()):
        with lock:
            g = conn.execute("SELECT * FROM grabs WHERE hash = ?", (item["hash"],)).fetchone()
            t = g and db.get_title(conn, g["title_id"])
            there = {r[0] for r in conn.execute("SELECT code FROM episodes WHERE hash = ?", (item["hash"],))}
            rel = g and db.release(conn, g["guid"])
        wanted = {c for c in g["codes"].split(",") if c} if g else set()
        if not g or g["error"] or item["stuck"] or (there and not wanted - there):
            continue
        error, new = None, 0
        try:
            files = qbit_client.finished_files(item)
            alone = [c for c in (rel["episodes"] if rel else "").split(",") if len(c) > 3]
            unseen = next((f for f in files if not os.path.exists(f)), None)
            if unseen:
                raise importer.ImportProblem(f"a balimedia nem látja a letöltött fájlt itt: {unseen}")
            found = importer.episodes(files, shows.file_codes, alone)
            for codes, video, subs in found:
                if set(codes) <= there:
                    continue
                res = rel["resolution"] if rel else arr.resolution_of(item["name"])
                path = importer.place_episode(video, subs, cfg.show_folder, t["title"], t["year"], codes, res, series_folder(t))
                with lock:
                    db.add_episodes(conn, t["id"], item["hash"], codes, path, res)
                log.info("import of %s: %s", os.path.basename(video), path)
                new += 1
            if item["done"] and not found:
                raise importer.ImportProblem("tömörített kiadás, ezt kézzel kell kicsomagolni" if any(importer.ARCHIVE.search(f) for f in files)
                                             else "nem látszik, melyik fájl melyik rész, ezt kézzel kell elrendezni")
        except qbit.QbitError as e:
            log.warning("download client: %s", e)
            continue
        except importer.ImportProblem as e:
            error = str(e)
        except OSError as e:
            error = f"fájlhiba: {e.strerror}"
        if error:
            log.info("import of %s: %s", item["name"], error)
        if error or item["done"]:
            with lock:
                db.grab_done(conn, item["hash"], error)
        done += new
    with lock:
        db.settle_shows(conn)
    if done:
        _play_links.clear()
    return done


_deleted = threading.Event()  # the players are to be watched for a while, as after an import


def importer_loop() -> None:
    look = 0  # rounds left to watch the players after a new movie: they read and identify the file in a minute or so
    while not stop.wait(IMPORT_EVERY_S):
        try:
            look = 6 if import_finished() or _deleted.is_set() else look - 1
            _deleted.clear()
            if look > 0:
                refresh_media()
        except Exception:
            log.exception("import crashed")


def import_error(title_id: int) -> str:
    with lock:
        return db.import_error(conn, title_id)




def has_import(title_id: int) -> bool:
    """Did we download this movie? Its download may still be in the client after the movie was deleted."""
    with lock:
        return bool(db.import_records(conn, title_id))


templates.env.globals["has_import"] = has_import  # rendered outside `lock`
templates.env.globals["import_error"] = import_error  # rendered outside `lock`


def translate() -> None:
    """Overviews in the chosen language from TMDB, when a TMDB key is set and a language is chosen."""
    if tmdb_client and cfg.language:
        tmdb.fill(conn, lock, tmdb_client, cfg.language)


def refresh_collection() -> None:
    global _collection
    if cfg.standalone:
        refresh_media()
        return
    try:
        _collection = library.collection(libs)
    except Exception as e:
        log.warning("collection refresh failed: %s", e)


_media_seen = False  # the players have been asked since the start, whatever they answered
_media: dict[str, list[dict]] = {}  # player -> its movies, as it last answered
_media_shows: dict[str, list[dict]] = {}  # the same for its series


def _still_there(series: list[dict]) -> list[dict]:
    """Without the episodes that are gone from our series folder; an unplugged disk is not an emptied library."""
    root = cfg.show_folder.rstrip("/") + "/"
    if not cfg.show_folder or not os.path.isdir(cfg.show_folder):
        return series
    return media.shows_without_gone(series, lambda path: path.startswith(root) and not os.path.exists(path))


def refresh_media() -> None:
    """Standalone mode: Saját média and the movies' statuses from the players. One that does not answer now counts with
    its last answer; until every one of them has answered once, no status changes."""
    global _collection, _media_seen
    _media_seen = True
    asked = list(players)
    for p in asked:
        try:
            _media[p.name] = media.collection(p.movies(), p.name)
        except Exception as e:
            log.warning("the movies of %s could not be read: %s", p.label, type(e).__name__)
        try:
            _media_shows[p.name] = _still_there(media.shows(p.shows(), p.name))
        except Exception as e:
            log.warning("the series of %s could not be read: %s", p.label, type(e).__name__)
    answers = [_media[p.name] for p in asked if p.name in _media]
    series = [_media_shows[p.name] for p in asked if p.name in _media_shows]
    items = media.merge(answers + series)
    if os.path.isdir(cfg.movie_folder):
        root = cfg.movie_folder.rstrip("/") + "/"
        items = media.without_gone(items, lambda path: path.startswith(root) and not os.path.exists(path))
    _collection = items
    if asked and len(series) == len(asked):
        on_disk = {i["ext_id"] for i in items if i["kind"] == SERIES}
        if on_disk or os.path.isdir(cfg.show_folder):  # as below: an unplugged disk
            with lock:
                db.sync_shows(conn, on_disk, os.path.isfile if os.path.isdir(cfg.show_folder) else lambda path: True)
    if not asked or len(answers) < len(asked):
        return
    on_disk = {i["ext_id"]: i["res"] or 0 for i in items if i["ext_id"] and i["kind"] == MOVIE}
    if on_disk or os.path.isdir(cfg.movie_folder):  # an unplugged disk is not an emptied library
        with lock:
            db.sync_media(conn, on_disk, os.path.isfile)


def on_disk_item(tmdb_id: int, kind: str = MOVIE) -> dict | None:
    return next((i for i in _collection if i["kind"] == kind and i["ext_id"] == tmdb_id), None)


def my_media(request: Request, kind: str | None) -> list[dict]:
    """Library items of one kind (None = both), each linked to its detail page (a library-only title
    gets its row on the first click, via /library/{kind}/{ext_id})."""
    if not _collection and not (cfg.standalone and _media_seen):  # a player that is down must not hold up every page
        refresh_collection()
    with lock:
        known = {(r["kind"], r["ext_id"]): r["id"] for r in conn.execute("SELECT id, kind, ext_id FROM titles")}
        if cfg.standalone:  # the players know series by their TMDB id
            known |= {(SERIES, tmdb_id): r["id"] for tmdb_id, r in db.series_by_tmdb(conn).items()}
        sent = {}
        for tid, tracker in conn.execute("SELECT DISTINCT title_id, indexer FROM releases WHERE sent = 1"):
            sent.setdefault(tid, []).append(tracker)
    out = []
    for i in _collection:
        if kind and i["kind"] != kind:
            continue
        tid = known.get((i["kind"], i["ext_id"]))
        href = f"/title/{tid}" if tid else f"/library/{i['kind']}/{i['ext_id']}"
        if cfg.standalone and not tid:
            href = f"/{'movie' if i['kind'] == MOVIE else 'show'}/{i['ext_id']}" if i["ext_id"] else ""  # "" = the player could not tell which one it is
        out.append(dict(i, href=href, trackers=i["trackers"] or sorted(sent.get(tid, []), key=str.lower)))
    return out


LOCAL_HOSTS = {"host.docker.internal", "localhost", "127.0.0.1", "172.17.0.1"}


def browser_url(api_url: str, host: str | None) -> str:
    """The address the app uses may only work from inside Docker; for links, swap such a host for the one
    the user is browsing from (the apps run on the same machine then)."""
    u = urlsplit(api_url)
    if u.hostname in LOCAL_HOSTS and host:
        return f"{u.scheme}://{host}:{u.port or 80}{u.path.rstrip('/')}"
    return api_url.rstrip("/")


NFO_PER_POLL, NFO_PAUSE_S = 20, 2  # gentle on the trackers: the backlog clears over a few hours


def fill_nfos() -> int:
    """Fetch a few never-read NFOs after each poll, newest first, so the lists judge resolution by the NFO
    without anyone opening the detail page. Stops at the first release it cannot read (session, tracker down)."""
    if not cfg.configured or not cfg.nfo_urls:
        return 0
    with lock:
        todo = db.nfo_todo(conn, cfg.nfo_urls, NFO_PER_POLL * 10)
    done = 0
    for guid, info_url, indexer in todo:
        template = cfg.nfo_urls.get(indexer.lower())
        if not nfo.page_of(info_url, template):
            continue  # no tracker page id: nothing to fetch, and no reason to stop
        if done >= NFO_PER_POLL or stop.is_set():
            break
        text = nfo.fetch(info_url, indexer, template)
        if text is None:
            break
        with lock:
            db.set_nfo(conn, guid, text)
        done += 1
        stop.wait(NFO_PAUSE_S)
    if done:
        log.info("nfo filled: %d", done)
    return done


NFO_FIND_RETRY_S = 86400  # a tracker whose NFO address was not found is tried again a day later


def find_nfo_address(indexer_id: int, name: str) -> str | None:
    """The tracker's NFO address, found from one of its release pages (the newest stored, else Prowlarr's newest)."""
    with lock:
        row = conn.execute("SELECT info_url FROM releases WHERE lower(indexer) = ? AND info_url IS NOT NULL "
                           "ORDER BY published DESC LIMIT 1", (name.lower(),)).fetchone()
    info_url = row[0] if row else next((r.get("infoUrl") for r in prowlarr.latest(indexer_id, arr.DEFAULT_CATS[MOVIE])
                                        if nfo.release_id(r.get("infoUrl"))), None)
    return nfo.discover(info_url, name)


def auto_nfo_addresses() -> int:
    """Fill in the NFO address of every watched tracker that has none: the user never has to work it out."""
    if not cfg.configured:
        return 0
    try:
        names = {i["id"]: i["name"] for i in prowlarr.indexers() if i["id"] in cfg.indexer_ids}
    except Exception as e:
        log.warning("tracker list from Prowlarr failed: %s", e)
        return 0
    with lock:
        tried = config.get_raw(conn, "nfo_discovery") or {}
    found = 0
    for iid, name in names.items():
        key = name.lower()
        if key in cfg.nfo_urls or time.time() - tried.get(key, 0) < NFO_FIND_RETRY_S:
            continue
        tried[key] = time.time()
        try:
            template = find_nfo_address(iid, name)
        except Exception as e:
            log.warning("NFO address search for %s failed: %s", name, e)
            template = None
        with lock:
            if template:
                config.save(conn, {"nfo_urls": dict(cfg.nfo_urls) | {key: template}})
            config.set_raw(conn, "nfo_discovery", tried)
        if template:
            found += 1
            reconfigure()
        log.info("NFO address of %s: %s", name, "found" if template else "not found, retried tomorrow")
    return found


def poller() -> None:
    while not stop.is_set():
        try:
            poll_once()
            check_waiting()
            check_followed()
            auto_nfo_addresses()
            fill_nfos()
        except Exception:
            log.exception("poll crashed")
        wake.wait(max(cfg.poll_minutes, 5) * 60)
        wake.clear()


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=importer_loop, daemon=True).start()
    yield
    stop.set()
    wake.set()


app = FastAPI(title="balimedia", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
SESSION = "balimedia_session"


def needs_own() -> None:
    """Routes of the standalone mode only."""
    if not cfg.standalone:
        raise HTTPException(404)


def needs_arr() -> None:
    """Routes that work through Radarr/Sonarr do not exist in standalone mode."""
    if cfg.standalone:
        raise HTTPException(404)


def go(request: Request, url: str) -> Response:
    """Redirect; htmx requests get HX-Redirect so the whole page moves, not just the swapped part."""
    if request.headers.get("HX-Request"):
        return Response(headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


@app.middleware("http")
async def gate(request: Request, call_next):
    """Everything needs a login; until the setup is complete every page leads to Beállítások."""
    path = request.url.path
    if path.startswith("/static/") or path == "/login":
        return await call_next(request)
    if not auth.token_ok(request.cookies.get(SESSION), session_secret):
        return go(request, "/login")
    if not cfg.configured and not path.startswith("/settings") and path != "/logout":
        return go(request, "/settings")
    return await call_next(request)


def _account() -> tuple[str | None, str | None]:
    """(username, password hash); either can be missing on an older install."""
    with lock:
        return config.get_raw(conn, "username"), config.get_raw(conn, "password_hash")


def _login_ctx(error: str = "", username: str = "") -> dict:
    user, stored = _account()
    # first: nothing set yet, choose both · pick_user: password set before usernames existed, choose one now
    return {"first": not stored, "pick_user": bool(stored) and not user, "error": error, "username": username}


def _bad_username(name: str) -> str:
    if not 3 <= len(name) <= 32 or not all(ch.isalnum() or ch in "._-" for ch in name):
        return "A felhasználónév 3–32 karakter: betű, szám, pont, kötőjel, aláhúzás."
    return ""


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", _login_ctx())


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form("")):
    username = username.strip()
    user, stored = _account()
    if not stored:  # the very first visit chooses the account
        error = (_bad_username(username)
                 or ("Legalább {} karakteres jelszó kell.".format(auth.MIN_LENGTH) if len(password) < auth.MIN_LENGTH
                     else "A két jelszó nem egyezik." if password != password2 else ""))
        if not error:
            with lock:
                config.set_raw(conn, "username", username)
                config.set_raw(conn, "password_hash", auth.hash_password(password))
    elif not user:  # older install: the right password lets you choose the username
        error = _bad_username(username) or ("" if auth.check_password(password, stored) else "Hibás jelszó.")
        if not error:
            with lock:
                config.set_raw(conn, "username", username)
    else:
        name_ok = hmac.compare_digest(username.lower().encode(), user.lower().encode())
        error = "" if auth.check_password(password, stored) and name_ok else "Hibás felhasználónév vagy jelszó."
    if error:
        time.sleep(1)  # slows down guessing
        return templates.TemplateResponse(request, "login.html", _login_ctx(error, username), status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION, auth.make_token(session_secret), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    return resp


@app.post("/logout")
def logout(request: Request):
    resp = go(request, "/login")
    resp.delete_cookie(SESSION)
    return resp


def _options(v: dict) -> dict:
    """The trackers, read live from Prowlarr with the address and key on the page (saved or just detected, so a fresh
    install needs one save). When it does not answer, an error text instead."""
    try:
        return {"indexers": Prowlarr(v["prowlarr_url"], v["prowlarr_key"], timeout=6).indexers()}
    except Exception as e:
        return {"indexers": None, "indexers_error": str(e)[:120]}


def settings_page(request: Request, draft: dict | None = None, message: str = "", error: str = ""):
    values = config.as_dict(cfg) | (draft or {})
    status = {"prowlarr": detect.check("prowlarr", values["prowlarr_url"], values["prowlarr_key"])}
    status["tmdb"] = tmdb.Tmdb(cfg.tmdb_key, timeout=6).check() if cfg.tmdb_key else (False, "nincs kulcs")
    for make in (jellyfin.Jellyfin, plex.Plex):
        url, key = values.get(f"{make.name}_url"), getattr(cfg, f"{make.name}_key")
        status[make.name] = make(url, key, timeout=6).check() if url and key else (False, "nincs beállítva")
    status["qbit"] = qbit_client.check() if qbit_client else (False, "nincs jelszó")
    status["folders"] = importer.check(cfg.qbit_folder, cfg.movie_folder, cfg.show_folder) if cfg.standalone else (False, "mentés után ellenőrzi")
    opts = _options(values)
    if opts.get("indexers") is not None:
        if not draft:
            sync_trackers(opts["indexers"])
        new_ids = {i["id"] for i in _tracker_news["new"]}
        opts["indexers"].sort(key=lambda i: (i["id"] not in new_ids, i["name"].lower()))  # new trackers first
    return templates.TemplateResponse(request, "settings.html", {
        "new_ids": {i["id"] for i in _tracker_news["new"]}, "gone": _tracker_news["gone"],
        "page": "settings", "s": values, "saved_keys": {a: bool(getattr(cfg, f"{a}_key")) for a in ("prowlarr", "tmdb", "jellyfin", "plex")} | {"qbit": bool(cfg.qbit_password)},
        "draft_key": (draft or {}).get("prowlarr_key", ""), "status": status,
        "opts": opts, "category_options": config.category_options, "default_cats": arr.DEFAULT_CATS, "langs": langs.LANGS, "configured": cfg.configured,
        "message": message, "error": error, "short": cfg.short, "username": _account()[0] or ""})


@app.get("/settings", response_class=HTMLResponse)
def settings_view(request: Request, saved: int = 0):
    return settings_page(request, message="Elmentve." if saved else "")


@app.post("/settings", response_class=HTMLResponse)
async def settings_save(request: Request):
    form = await request.form()
    values: dict = {}
    if form.get("mode") == config.OWN:  # an older install leaving Radarr/Sonarr
        values["mode"] = config.OWN
    if "prowlarr_url" in form:
        values["prowlarr_url"] = str(form["prowlarr_url"]).strip().rstrip("/")
    key = str(form.get("prowlarr_key", "")).strip()
    if key:  # empty = keep the saved key (it is never sent back to the browser)
        values["prowlarr_key"] = key
    if str(form.get("tmdb_key", "")).strip():
        values["tmdb_key"] = str(form["tmdb_key"]).strip()
    for name in ("jellyfin", "plex"):
        if str(form.get(f"{name}_key", "")).strip():
            values[f"{name}_key"] = str(form[f"{name}_key"]).strip()
        if f"{name}_url" in form:  # empty = this player is not used
            values[f"{name}_url"] = str(form[f"{name}_url"]).strip().rstrip("/")
    for name in ("qbit_url", "qbit_user", "qbit_folder", "movie_folder", "show_folder"):
        if str(form.get(name, "")).strip():
            values[name] = str(form[name]).strip().rstrip("/")
    if form.get("qbit_password"):
        values["qbit_password"] = str(form["qbit_password"])
    if "indexers_shown" in form:
        values["indexer_ids"] = [int(v) for v in form.getlist("indexer") if str(v).isdigit()]
        values["tracker_short"] = {k[6:]: str(v).strip()[:8] for k, v in form.items()
                                   if k.startswith("short_") and str(v).strip()}
        values["nfo_urls"] = {k[4:]: str(v).strip() for k, v in form.items()
                              if k.startswith("nfo_") and "{id}" in str(v)}
        cats: dict = {}
        for k in {k for k in form.keys() if k.startswith("cat_")}:  # cat_<indexer id>_<movie|series>
            _, iid, kind = k.split("_", 2)
            if iid.isdigit() and kind in (MOVIE, SERIES):
                cats.setdefault(iid, {})[kind] = sorted({int(v) for v in form.getlist(k) if str(v).isdigit()})
        for k in form.keys():
            if k.startswith("catlang_") and k[8:].isdigit():  # the tracker's chosen categories are all in our language
                cats.setdefault(k[8:], {})["native"] = True
        values["categories"] = cats
    for name in ("min_resolution", "language", "poll_minutes"):
        if name in form:
            values[name] = form.get(name)
    if values.get("language", "") not in ("", *langs.LANGS):
        values["language"] = cfg.language
    if "poll_minutes" in values:
        values["poll_minutes"] = max(5, int(values["poll_minutes"] or 15))
    try:
        with lock:
            config.save(conn, values)
    except (TypeError, ValueError) as e:
        return settings_page(request, error=f"Hibás érték: {e}")
    was_ready, old_mode, old_lang, old_tmdb = cfg.configured, cfg.mode, cfg.language, cfg.tmdb_key
    reconfigure()
    if cfg.language != old_lang:
        with lock:  # translations of the old language must not linger
            conn.execute("UPDATE titles SET overview_tr = NULL, overview_tr_lang = NULL")
            conn.commit()
    if (cfg.language, cfg.tmdb_key) != (old_lang, old_tmdb):
        threading.Thread(target=translate, daemon=True).start()
    if "indexers_shown" in form:
        sync_trackers(seen=True)  # every tracker on the page has now been seen
    log.info("settings saved (%s)", ", ".join(sorted(k for k in values if k not in config.SECRETS)))
    if cfg.configured and (not was_ready or cfg.mode != old_mode):
        wake.set()  # first complete setup in this mode: fetch the trackers now
    return go(request, "/settings?saved=1")


@app.post("/settings/nfo-find", response_class=HTMLResponse)
def settings_nfo_find(indexer: int = Form(...)):
    """Keresés: find the tracker's NFO address now and put it in the field (still to be saved)."""
    try:
        name = next(i["name"] for i in prowlarr.indexers() if i["id"] == indexer)
        template = find_nfo_address(indexer, name)
    except Exception as e:
        return f'<span class="err">A Prowlarr nem válaszolt: {html.escape(str(e))[:120]}</span>'
    if not template:
        return ('<span class="err">Nem találtam: a tracker kiadásoldalán nincs felismerhető NFO, vagy nincs a '
                'Prowlarrban tárolt belépés hozzá. Kézzel is beírhatod.</span>')
    field = html.escape("nfo_" + name.lower())
    return (f'<span class="ok">Megtaláltam, a mentéssel rögzül.</span>'
            f'<input type="hidden" class="found-nfo" data-field="{field}" value="{html.escape(template)}">'
            f'<script>(function(s){{var f=document.querySelector(\'input[name="\'+s.dataset.field+\'"]\');'
            f'if(f)f.value=s.value;}})(document.currentScript.previousElementSibling)</script>')


@app.post("/settings/nfo-test", response_class=HTMLResponse)
async def settings_nfo_test(request: Request):
    """Próba: read the NFO of the tracker's newest release with the address typed in, before saving it.
    The button sits in the settings form, so htmx sends every field: `field` names this row's NFO address."""
    form = await request.form()
    indexer = int(form.get("indexer", 0) or 0)
    template = str(form.get(str(form.get("field", "")), "")).strip()
    import anyio
    return await anyio.to_thread.run_sync(nfo_test, indexer, template)


def nfo_test(indexer: int, template: str) -> str:
    if "{id}" not in template:
        return '<span class="err">Az NFO-címben kell lennie {id} résznek.</span>'
    try:
        name = next(i["name"] for i in prowlarr.indexers() if i["id"] == indexer)
        with lock:
            row = conn.execute("SELECT info_url FROM releases WHERE lower(indexer) = ? AND info_url IS NOT NULL "
                               "ORDER BY published DESC LIMIT 1", (name.lower(),)).fetchone()
        info_url = row[0] if row else next((r.get("infoUrl") for r in prowlarr.latest(indexer, arr.DEFAULT_CATS[MOVIE])
                                            if nfo.release_id(r.get("infoUrl"))), None)
    except Exception as e:
        return f'<span class="err">A Prowlarr nem válaszolt: {html.escape(str(e))[:120]}</span>'
    if not nfo.page_of(info_url, template):
        return '<span class="err">Nincs olyan friss kiadás, amelynek a tracker-oldalán szám szerepel.</span>'
    text = nfo.fetch(info_url, name, template)
    if text is None:
        return ('<span class="err">Nem sikerült: nincs a Prowlarrban tárolt belépés ehhez a trackerhez, '
                'vagy a tracker nem válaszolt.</span>')
    if not text:
        return '<span class="err">Az oldal betöltött, de NFO nincs rajta: ellenőrizd a címet.</span>'
    found = " · ".join(t for _, _, t in nfo.labels(nfo.parse(text))[:3])
    return f'<span class="ok">Működik: {html.escape(found or "NFO beolvasva, minőségi adat nélkül")}</span>'


@app.post("/settings/detect", response_class=HTMLResponse)
def settings_detect(request: Request):
    """Look for Prowlarr; the found address / key fill the form, still to be saved."""
    draft, url, key = {}, detect.find_url("prowlarr"), detect.find_key("prowlarr")
    if url:
        draft["prowlarr_url"] = url
    if key and not cfg.prowlarr_key:
        draft["prowlarr_key"] = key
    msg = ("Megtalálva: Prowlarr. Ellenőrizd, majd mentsd el." if url
           else "Nem találtam a szokásos címeken; add meg kézzel.")
    return settings_page(request, draft=draft, message=msg)


_plex_signin: plex.SignIn | str | None = None  # the one going on, or why it could not start


@app.get("/settings/plex/login")
def plex_login():
    """Opened in a new tab: on to Plex's own sign-in page. The settings page asks plex_poll meanwhile."""
    global _plex_signin
    with lock:
        client_id = config.get_raw(conn, "plex_client_id")
        if not client_id:
            client_id = str(uuid.uuid4())
            config.set_raw(conn, "plex_client_id", client_id)
    try:
        _plex_signin = plex.SignIn(client_id)
    except plex.PlexError as e:
        _plex_signin = str(e)
        return HTMLResponse(f"{html.escape(str(e))}; ezt a lapot bezárhatod.", status_code=502)
    return RedirectResponse(_plex_signin.url, status_code=303)


@app.post("/settings/plex/poll", response_class=HTMLResponse)
def plex_poll(plex_url: str = Form("")):
    """Has the user signed in yet? Then the server's token is saved."""
    global _plex_signin
    signin, url = _plex_signin, plex_url.strip().rstrip("/")
    waiting = ('<span class="conn-state" hx-post="/settings/plex/poll" hx-trigger="load delay:2s" hx-swap="outerHTML" '
               'hx-include="[name=plex_url]">várom, hogy a másik lapon belépj…</span>')
    if signin is None:
        return waiting  # the other tab has not got here yet
    error = signin if isinstance(signin, str) else "lejárt, kezdd újra" if signin.expired else ""
    if not error:
        try:
            token = signin.token(plex.Plex(url, "", timeout=6).server_id())
        except plex.PlexError as e:
            error = str(e)
        except Exception as e:
            error = f"a Plex szerver nem érhető el ezen a címen ({type(e).__name__})"
        else:
            if not token:
                return waiting
            with lock:
                config.save(conn, {"plex_url": url, "plex_key": token})
            reconfigure()
            threading.Thread(target=refresh_collection, daemon=True).start()
            log.info("signed in to Plex")
    _plex_signin = None
    if error:
        return f'<span class="conn-state bad">● {html.escape(error)}</span>'
    return '<span class="conn-state ok">● bejelentkezve és elmentve</span>'


@app.post("/settings/password", response_class=HTMLResponse)
def settings_password(request: Request, current: str = Form(...), username: str = Form(...),
                      new: str = Form(""), new2: str = Form("")):
    """Change the username and/or the password (empty new password = keep it)."""
    global session_secret
    username = username.strip()
    user, stored = _account()
    if not auth.check_password(current, stored):
        time.sleep(1)
        return settings_page(request, error="A jelenlegi jelszó hibás.")
    if err := _bad_username(username):
        return settings_page(request, error=err)
    if new and (len(new) < auth.MIN_LENGTH or new != new2):
        return settings_page(request, error=f"Az új jelszó legalább {auth.MIN_LENGTH} karakter, és a kettő egyezzen.")
    with lock:
        config.set_raw(conn, "username", username)
        if new:
            config.set_raw(conn, "password_hash", auth.hash_password(new))
        session_secret = auth.new_secret()  # logs out every other browser
        config.set_raw(conn, "session_secret", session_secret)
    resp = go(request, "/settings?saved=1")
    resp.set_cookie(SESSION, auth.make_token(session_secret), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    return resp


def titles(**kw) -> list[dict]:
    with lock:  # marked: matches that Sonarr took for a series, stored in the other mode, stay out of sight
        return db.query_titles(conn, cfg.min_resolution, language=cfg.language, marked=cfg.standalone, **kw)


def current_tracker(request: Request) -> str:
    """Selected tracker ('' = all): from ?tracker= when present, else the cookie. Unknown names count as ''."""
    value = request.query_params.get("tracker", request.cookies.get("tracker", ""))
    with lock:
        return value if value in db.trackers(conn) else ""


def new_episode_count(request: Request) -> int:
    """Episodes on the Új részek page (same tracker filter), shown next to its menu label."""
    if cfg.standalone:
        return sum(len(t["new_eps"]) for t in followed_shows())
    return sum(len(t["new_eps"]) for t in titles(kind=SERIES, statuses=IN_LIBRARY, tracker=current_tracker(request)))


templates.env.globals["new_episode_count"] = new_episode_count  # rendered outside `lock`


def page(request: Request, template: str, ctx: dict):
    tracker = current_tracker(request)
    with lock:
        ctx.update(tracker=tracker, trackers=db.trackers(conn))
    resp = templates.TemplateResponse(request, template, ctx)
    if "tracker" in request.query_params:
        resp.set_cookie("tracker", tracker, max_age=365 * 86400, samesite="lax")
    return resp


def awaited(kind: str | None = None) -> list[dict]:
    """Letöltésre vár: what is requested or on the waiting list; in standalone mode also the followed series, until
    they are over and something of them is there: what is still running has episodes to wait for."""
    found = titles(kind=kind, statuses=("requested", "waiting"), any_release=cfg.standalone)
    if cfg.standalone and kind != MOVIE:
        today = date.today().isoformat()
        followed = [t for t in titles(kind=SERIES, statuses=("new", "have"), any_release=True, followed=True)
                    if t["status"] == "new" or not t["run"] or t["run"]["cls"] in ("on", "soon")]
        for t in followed:
            t["next_air"] = t["tv_next"] if (t["tv_next"] or "") >= today else None
        found += sorted(followed, key=lambda t: (not t["next_air"], t["next_air"] or "", t["title"]))
    return found


@app.get("/", response_class=HTMLResponse)
def discover(request: Request):
    tr = current_tracker(request)
    waiting = awaited()[:30]
    films = ("friss a trackereken", "Filmek", "/movies", True, titles(kind=MOVIE, statuses=VISIBLE, tracker=tr, limit=30),
             "nincs megfelelő kiadás")
    series = ("friss a trackereken", "Sorozatok", "/series", True, titles(kind=SERIES, statuses=VISIBLE, tracker=tr, limit=30),
              "nincs megfelelő kiadás")
    if cfg.standalone:
        news = [t for t in followed_shows() if t["new_eps"]]
        rows = [("a követett sorozataidhoz", "Új részek", "/requests", False, news, None), films, series, ("balimedia", "Letöltésre vár", "/requests", False, waiting, None)]
        return page(request, "discover.html", {"rows": rows, "page": "discover", "mine": my_media(request, None)})
    new_eps = [t for t in titles(kind=SERIES, statuses=IN_LIBRARY, tracker=tr) if t["new_eps"]]
    rows = [
        # eyebrow, heading, link, tracker selector?, items, text when empty (None = hide the row)
        ("a sorozataidhoz", "Új részek", "/episodes", True, new_eps[:30], None),
        films,
        series,
        ("radarr · sonarr", "Letöltésre vár", "/requests", False, waiting, None),
    ]
    return page(request, "discover.html", {"rows": rows, "page": "discover", "mine": my_media(request, None)})


@app.get("/media/poster/{player}/{item_id}")
def media_poster(player: str, item_id: str):
    """A movie's poster out of a player, whose address the browser may not reach."""
    source = next((p for p in players if p.name == player), None)
    if not cfg.standalone or not source or not item_id.isalnum():
        raise HTTPException(404)
    try:
        image, kind = source.poster(item_id)
    except Exception:
        raise HTTPException(404)
    return Response(image, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/library/{kind}/{ext_id}", dependencies=[Depends(needs_arr)])
def library_item(request: Request, kind: str, ext_id: int):
    """A Saját média card whose title never showed up on the trackers: give it a title row, open its page."""
    if kind not in libs:
        raise HTTPException(404)
    with lock:
        row = conn.execute("SELECT id FROM titles WHERE kind = ? AND ext_id = ?", (kind, ext_id)).fetchone()
    if row is None:
        item = libs[kind].find(ext_id)
        if not item:
            raise HTTPException(404)
        with lock:
            tid = db.upsert_title(conn, kind, library.as_lookup(item), in_library=True)
            conn.commit()
        resync(tid)
    else:
        tid = row[0]
    return RedirectResponse(f"/title/{tid}", status_code=303)


def shown_releases(request: Request, t: dict, of=lambda r: True) -> dict:
    """The releases table of a movie's page: only the selected tracker's, and how many the others have."""
    rows, tracker = [r for r in release_rows(t) if of(r)], current_tracker(request) if cfg.standalone else ""
    mine = [r for r in rows if not tracker or r["indexer"] == tracker]
    return {"releases": mine, "elsewhere": len(rows) - len(mine), "tracker": tracker}


def own_disk(f: dict) -> dict:
    """The "a lemezen" box of a movie we put in place, in the shape library.details gives."""
    return {"path": f["path"], "added": f["at"][:10], "file": {
        "quality": f"{f['res']}p" if f["res"] else "?", "res": f["res"], "size": f["size"], "release": f["name"], "added": f["at"][:10]}}


def wish(t) -> dict:
    """The least resolution and the language ('' = any) a title may be downloaded in: its own choice, else the settings."""
    own = cfg.standalone
    res = t["want_res"] if own and t["want_res"] is not None else cfg.min_resolution
    lang = t["want_lang"] if own and t["want_lang"] is not None else cfg.language
    return {"res": res, "lang": lang, "label": f"{res}p+ · {langs.label(lang).lower()}"}


RESOLUTIONS = (720, 1080, 2160)
templates.env.globals.update(wish=wish, resolutions=RESOLUTIONS, all_langs=langs.LANGS)


def fits_of(t):
    """-> fits(release): does it pass the resolution and language filters of this title?"""
    want = wish(t)
    return lambda r: r["resolution"] >= want["res"] and (not want["lang"] or f",{want['lang']}," in r["langs"])


def release_rows(t: dict) -> list[dict]:
    """The stored releases of a title, ready for releases.html."""
    with lock:
        rels, records = db.releases_of(conn, t["id"]), db.import_records(conn, t["id"])
    fits, own_movie = fits_of(t), cfg.standalone and t["kind"] == MOVIE
    files = [f["path"] for f in (on_disk_item(t["ext_id"]) or {}).get("files", [])] if own_movie else []
    for r in rels:
        r["fits"] = fits(r)
        r["state"] = movies.state_of(r, t["status"], records, files) if own_movie else db.release_state(t, r)
        r["pack"] = t["kind"] == MOVIE and movies.is_pack(r["name"])
        info = nfo.parse(r["nfo"]) if r["nfo"] else {}
        r["labels"], r["rate"] = (nfo.labels(info) if info else []), nfo.video_rate(info)
    if cfg.standalone:  # what fits the filters first, then the sharpest, then the most shared
        rels.sort(key=lambda r: (r["fits"], r["resolution"], r["peers"] or 0), reverse=True)
    return rels


@app.get("/search", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def search(request: Request, q: str = ""):
    """Any movie or series by name, from TMDB: also the ones that are not new on the trackers. ?kind= narrows it to one of
    the two, and is remembered like the tracker."""
    q, found, error = q.strip()[:200], {}, ""
    only = request.query_params.get("kind", request.cookies.get("search_kind", ""))
    only = only if only in (MOVIE, SERIES) else ""
    asked = {kind: lib for kind, lib in libs.items() if only in ("", kind)}
    if q and asked:
        try:
            with ThreadPoolExecutor(2) as pool:
                found = dict(zip(asked, pool.map(lambda lib: lib.search(q), asked.values())))
        except movies.TmdbError as e:
            error = str(e)
    with lock:
        known = {(i["kind"], i["ext_id"]): "have" for i in _collection if i["ext_id"]}
        known |= {(MOVIE, r["ext_id"]): r["status"] for r in conn.execute("SELECT ext_id, status FROM titles WHERE kind = 'movie'")}
        known |= {(SERIES, tmdb_id): r["status"] for tmdb_id, r in db.series_by_tmdb(conn).items()}
    for kind, hits in found.items():
        for m in hits:
            m["status"] = known.get((kind, m["tmdb_id"]))
    resp = page(request, "search.html", {"page": "search", "q": q, "only": only, "movies": found.get(MOVIE), "series": found.get(SERIES), "error": error})
    if "kind" in request.query_params:
        resp.set_cookie("search_kind", only, max_age=365 * 86400, samesite="lax")
    return resp


@app.get("/movie/{tmdb_id}", dependencies=[Depends(needs_own)])
def open_movie(tmdb_id: int):
    """A search result was clicked: give the movie a title row if it has none, open its page."""
    with lock:
        row = conn.execute("SELECT id FROM titles WHERE kind = 'movie' AND ext_id = ?", (tmdb_id,)).fetchone()
    if row:
        return RedirectResponse(f"/title/{row[0]}", status_code=303)
    try:
        item = libs[MOVIE].by_id(tmdb_id) if MOVIE in libs else None
    except movies.TmdbError as e:
        raise HTTPException(502, str(e))
    if not item:
        raise HTTPException(404)
    with lock:
        mine = on_disk_item(tmdb_id)
        tid = db.upsert_title(conn, MOVIE, item, in_library=bool(mine))
        if mine:
            conn.execute("UPDATE titles SET file_res = ? WHERE id = ?", (mine["res"], tid))
        conn.commit()
    threading.Thread(target=translate, daemon=True).start()
    return RedirectResponse(f"/title/{tid}", status_code=303)


@app.get("/show/{tmdb_id}", dependencies=[Depends(needs_own)])
def open_show(tmdb_id: int):
    """Like open_movie, for a series."""
    with lock:
        row = db.series_by_tmdb(conn).get(tmdb_id)
    if row:
        return RedirectResponse(f"/title/{row['id']}", status_code=303)
    try:
        item = libs[SERIES].by_id(tmdb_id) if SERIES in libs else None
    except movies.TmdbError as e:
        raise HTTPException(502, str(e))
    if not item:
        raise HTTPException(404)
    with lock:
        tid = db.upsert_title(conn, SERIES, item, in_library=bool(on_disk_item(tmdb_id, SERIES)))
        conn.commit()
    threading.Thread(target=translate, daemon=True).start()
    return RedirectResponse(f"/title/{tid}", status_code=303)


_searched: dict[int, tuple[float, list[str]]] = {}  # title id -> (when, trackers that failed); results are in the database
SEARCH_CACHE_S = 600
_links: dict[str, str] = {}  # guid -> Prowlarr's download link; kept in memory only, because it carries the API key


def watched_trackers(kind: str) -> tuple[dict[str, str], dict[int, list[int]]]:
    """Prowlarr's names by indexer id, and {indexer id: the categories chosen for it} of the watched ones."""
    with lock:
        names = config.get_raw(conn, "known_indexers") or {}
    return names, {i: (cfg.categories.get(str(i)) or {}).get(kind) or [] for i in cfg.indexer_ids
                   if names.get(str(i), f"#{i}") not in _tracker_news["gone"]}


def store_found(t: dict, results: list[dict]) -> None:
    """Keep what a search found for a title."""
    with lock:
        for r in results:
            db.add_found(conn, r, t["id"])
            if r.get("downloadUrl"):
                _links[r["guid"]] = r["downloadUrl"]
            lang = ingest.native_lang(r, cfg.categories.get(str(r.get("indexerId"))), cfg.language or t["want_lang"] or "")
            if lang:
                db.add_lang(conn, r["guid"], lang)
        conn.commit()


_show_searches: dict[tuple, tuple[float, dict]] = {}  # (title id, season or None) -> (when, {"failed", "counts"})
_show_locks: dict[int, threading.Lock] = {}  # title id -> two seasons opened at once must not start the same search


def search_show(t: dict, season: int | None, fresh: bool = False) -> list[str]:
    """Search the watched trackers for a series and store what they have. By IMDb id first, for all seasons at once; where
    that gives nothing, or so much that it may not be all, the open season is searched by name too. Within 10 minutes the
    last search counts. Returns the trackers that failed. Raises TmdbError."""
    names, ids = watched_trackers(SERIES)
    label = lambda failed: sorted(names.get(str(i), f"#{i}") for i in failed)

    def step(key, trackers: dict, queries, called: set[str]) -> dict:
        when, last = _show_searches.get(key, (0, None))
        if last and not (fresh or last["failed"] or time.time() - when > SEARCH_CACHE_S):
            return last
        found, failed = shows.ask_trackers(prowlarr, queries, trackers)
        mine = {r["guid"]: r for rels in found.values() for r in rels if shows.belongs(r, t["imdb"], called, t["year"])}
        store_found(t, list(mine.values()))
        log.info("search for %s (%s): %d release(s), failed: %s", t["title"], key[1] or "id", len(mine), label(failed) or "-")
        last = {"failed": failed, "counts": {i: len(rels) for i, rels in found.items()}}
        _show_searches[key] = (time.time(), last)
        return last

    with _show_locks.setdefault(t["id"], threading.Lock()):
        by_id = step((t["id"], None), ids, ["{ImdbId:%s}" % t["imdb"]], set()) if t["imdb"] else {"failed": set(), "counts": {}}
        failed = set(by_id["failed"])
        rest = {i: c for i, c in ids.items() if i not in failed and not 0 < by_id["counts"].get(i, 0) < shows.FULL}
        if season is not None and rest:
            called = libs[SERIES].names(t["tmdb_id"])
            unique = {movies.norm(n): n for n in called if movies.norm(n)}.values()
            failed |= step((t["id"], season), rest, [f"{movies.for_search(n)} S{season:02d}" for n in unique], called)["failed"]
    return label(failed)


def _own_show(title_id: int) -> dict:
    found = titles_any_res(title_id)
    if not found or found[0]["kind"] != SERIES or SERIES not in libs or not found[0]["tmdb_id"]:
        raise HTTPException(404)
    return found[0]


@app.get("/titles/{title_id}/show", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def show_seasons(request: Request, title_id: int):
    """Lazy-loaded on a series' page: its seasons; each one loads when it is opened, the newest at once."""
    t = _own_show(title_id)
    try:
        found = libs[SERIES].seasons(t["tmdb_id"])
    except movies.TmdbError as e:
        return f'<div class="note bad">{html.escape(str(e))}</div>'
    have = have_eps(t)
    today = date.today().isoformat()
    for s in found:
        s["have"] = sum(code.startswith(f"S{s['n']:02d}E") for code in have)
        s["aired"] = bool(s["date"]) and s["date"] <= today
    first = next((s["n"] for s in found if s["aired"]), found[0]["n"] if found else None)
    return templates.TemplateResponse(request, "show_seasons.html", {"t": t, "seasons": found, "first": first})


@app.get("/titles/{title_id}/show/{season}", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def show_season(request: Request, title_id: int, season: str, fresh: int = 0):
    """One season: its episodes and releases. 'rest' = the releases whose name marks no season (old complete packs)."""
    t, n = _own_show(title_id), int(season) if season.isdigit() else None
    if n is None and season != "rest":
        raise HTTPException(404)
    return _show_season(request, t, n, bool(fresh))


def _show_season(request: Request, t: dict, n: int | None, fresh: bool = False, message: str = "", problem: str = ""):
    failed, error, eps = [], "", []
    try:
        failed = search_show(t, n, fresh)
        eps = libs[SERIES].episodes(t["tmdb_id"], n) if n is not None else []
    except movies.TmdbError as e:
        error = str(e)
    table = shown_releases(request, t, lambda r: any(c[:3] == f"S{n:02d}" for c in r["episodes"].split(",")) if n is not None else not r["episodes"])
    table["releases"].sort(key=lambda r: (len(r["episodes"]) == 6, -int(r["episodes"][4:6]) if len(r["episodes"]) == 6 else 0))
    have, coming = have_eps(t), coming_of(t["id"])
    with lock:
        brought = {g["guid"]: set(g["codes"]) for g in db.grabs_of(conn, t["id"])}
    for r in table["releases"]:  # its button: is what it brought still on its way, there, or gone again?
        codes = {c for c in brought.get(r["guid"], ()) if n is None or c[:3] == f"S{n:02d}"}
        r["state"] = "queued" if codes & coming else "have" if codes & have.keys() else "get"
    view = shows.season_view(n, eps, table["releases"], fits_of(t), have, date.today().isoformat(), coming) if n is not None else None
    pack = next(iter(shows.packs_of(table["releases"], n, fits_of(t))), None) if n is not None else None
    return templates.TemplateResponse(request, "show_season.html", {
        "pack": pack if pack and "," not in pack["episodes"] else None,  # the size of a bigger pack says nothing about one season
        "t": t, "view": view, **table, "failed_trackers": failed, "error": error, "searched": True, "row_from": ((n or 0) + 1) * 1000,
        "season": "rest" if n is None else n, "message": message, "problem": problem,
        "again": f"/titles/{t['id']}/show/{'rest' if n is None else n}?fresh=1", "again_target": f"#season-{'rest' if n is None else n}"})


def have_eps(t: dict) -> dict[str, int]:
    """{code: resolution} of the episodes on the disk: what the players know, and what we have just put there."""
    with lock:
        ours = db.own_episodes(conn, t["id"])
    return (on_disk_item(t["tmdb_id"], SERIES) or {}).get("eps", {}) | ours


def coming_of(title_id: int) -> set[str]:
    """Episodes that are in the download client."""
    with lock:
        return {c for g in db.coming(conn, title_id) for c in g["codes"]}


@app.post("/titles/{title_id}/show/{season}", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def get_season(request: Request, title_id: int, season: int, ep: int = Form(0)):
    """Letöltés: one episode, or (ep = 0) what is missing of the season."""
    t, tracker, message, problem = _own_show(title_id), current_tracker(request), "", ""
    try:
        search_show(t, season)
        eps = libs[SERIES].episodes(t["tmdb_id"], season)
    except movies.TmdbError as e:
        return _show_season(request, t, season, problem=str(e))
    mark = f"S{season:02d}"
    with _sending:  # two clicks must not send the same episode twice
        have, coming = have_eps(t), coming_of(title_id)
        rels = [r for r in release_rows(t) if tracker in ("", r["indexer"])]
        states = {e["code"]: e["state"] for e in shows.season_view(season, eps, rels, fits_of(t), have, date.today().isoformat(), coming)["eps"]}
        missing = [c for c, state in states.items() if state in ("get", "pack") and (not ep or c == f"{mark}E{ep:02d}")]
        untouched = not ep and not any(c[:3] == mark for c in (*have, *coming))
        if missing:
            got, problem = get_episodes(t, season, missing, untouched, tracker)
            message = f"Elküldve a letöltőnek: {len(got)} rész." if len(got) > 1 else f"Elküldve a letöltőnek: {got[0]}." if got else ""
            problem = problem and f"Nem minden sikerült: {problem}." if got else f"Sikertelen: {problem or 'nincs rá alkalmas kiadás'}."
        else:
            problem = "Nincs most letölthető rész."
    response = _show_season(request, t, season, message=message, problem=problem)
    response.headers["HX-Trigger"] = "grabbed"
    return response


@app.get("/titles/{title_id}/actions", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def show_actions(request: Request, title_id: int):
    """The buttons and downloads at the top of a series' page, asked again while something downloads."""
    _own_show(title_id)
    return _render(request, title_id, "detail")


@app.post("/titles/{title_id}/follow", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def follow(request: Request, title_id: int, on: int = Form(1), auto: int | None = Form(None)):
    """Követés: nothing is downloaded now, only the episodes that air from today on. auto=0: not even those, only shown."""
    _own_show(title_id)
    with lock:
        if auto is not None:
            conn.execute("UPDATE titles SET wait_auto = ?, wait_checked = NULL WHERE id = ?", (int(bool(auto)), title_id))
        db.follow(conn, title_id, bool(on))
    return _render(request, title_id, "detail")


def search_trackers(t: dict, fresh: bool = False) -> tuple[list[str], str]:
    """Search the watched trackers for a movie and store what they have; within 10 minutes the last search counts.
    Returns the trackers that failed, and an error text."""
    when, failed = _searched.get(t["id"], (0, []))
    if not (fresh or failed or time.time() - when > SEARCH_CACHE_S):
        return failed, ""
    names, ids = watched_trackers(MOVIE)
    try:
        results, dead = movies.find_releases(prowlarr, libs[MOVIE], t, ids)
    except movies.TmdbError as e:
        return [], str(e)
    store_found(t, results)
    failed = [names.get(str(i), f"#{i}") for i in dead]
    _searched[t["id"]] = (time.time(), failed)
    log.info("search for %s: %d release(s), failed: %s", t["title"], len(results), failed or "-")
    return failed, ""


def send(t: dict, rel: dict) -> None:
    """Hand one release of a movie to the download client. Raises qbit.QbitError with the reason."""
    if not qbit_client:
        raise qbit.QbitError("nincs beállítva a letöltő")
    if rel["guid"] not in _links:  # after a restart, or an old search: the link is asked again
        search_trackers(t, fresh=True)
    url = _links.get(rel["guid"])
    if not url:
        raise qbit.QbitError("a tracker most nem találja ezt a kiadást")
    file = qbit.fetch_release(url)
    try:
        qbit_client.add(file, t["ext_id"], cfg.qbit_folder)
    except qbit.AlreadyThere:
        with lock:
            again = db.put_back(conn, t["id"])  # still shared, only deleted from the library: link it again
        if not again:
            raise
    log.info("sent to the download client: %s (%s)", rel["name"], rel["indexer"])
    with lock:
        db.set_sent(conn, t["id"], rel["guid"])


def send_show(t: dict, rel: dict, wanted=None) -> list[str]:
    """Hand a series release to the download client. `wanted`: only these episodes of it (the other files stay switched
    off), None = everything. Returns the episodes it brings. Raises qbit.QbitError with the reason."""
    if not qbit_client:
        raise qbit.QbitError("nincs beállítva a letöltő")
    if rel["guid"] not in _links:  # after a restart: the link is asked again
        first = rel["episodes"][1:3]
        try:
            search_show(t, int(first) if first else None, fresh=True)
        except movies.TmdbError as e:
            raise qbit.QbitError(str(e))
    url = _links.get(rel["guid"])
    if not url:
        raise qbit.QbitError("a tracker most nem találja ezt a kiadást")
    file = qbit.fetch_release(url)
    item, paths = qbit.contents(file)
    videos = [p for p in paths if p.lower().endswith(shows.VIDEO) and not importer.is_sample(p)]
    inside = {c for p in videos for c in shows.file_codes(p)} or {c for c in rel["episodes"].split(",") if len(c) > 3}
    everything = wanted is None or (videos and all(set(shows.file_codes(p)) & set(wanted) for p in videos))
    if everything:
        qbit_client.add(file, t["tmdb_id"], cfg.qbit_folder, SERIES)
        codes = inside
    else:
        codes = inside & set(wanted)
        if not codes or not videos:
            raise qbit.QbitError("a csomagban nem látszanak külön a részek, ezt kézzel kell letölteni")
        qbit_client.add_part(file, t["tmdb_id"], cfg.qbit_folder, lambda path: set(shows.file_codes(path)) & codes and not importer.is_sample(path))
    log.info("sent to the download client: %s (%s), %s", rel["name"], rel["indexer"], ",".join(sorted(codes)) if wanted is not None else "all")
    with lock:
        db.add_grab(conn, t["id"], item, rel, codes)
    return sorted(codes)


def get_episodes(t: dict, season: int, missing: list[str], untouched: bool, tracker: str) -> tuple[list[str], str]:
    """Download these episodes the way shows.plan says -> (the ones that are coming, what went wrong)."""
    rels = [r for r in release_rows(t) if any(c[:3] == f"S{season:02d}" for c in r["episodes"].split(","))]
    fits = fits_of(t)
    picks, left = shows.plan(season, missing, untouched, rels, fits, tracker)
    coming, errors = [], []
    for rel, _ in picks:
        try:
            coming += send_show(t, rel)
        except qbit.QbitError as e:
            errors.append(str(e))
            left += [c for c in rel["episodes"].split(",") if c in missing]
    for pack in shows.packs_of(rels, season, fits, tracker)[:PACKS_TRIED] if left else ():
        try:
            got = send_show(t, pack, shows.whole(season) if untouched else left)
            coming += got
            left = [c for c in left if c not in got]
        except qbit.QbitError as e:
            errors.append(str(e))
        if not left or untouched and coming:
            break
    return coming, "; ".join(dict.fromkeys(errors)) if left else ""


PACKS_TRIED = 3  # each costs a file from the tracker, and some have a daily limit

WAIT_EVERY_S = 6 * 3600  # a movie nobody has yet is searched for this often; a fitting new upload starts a search at once
WAIT_RETRY_S = 3600  # sooner when a tracker or the download client did not answer
WAIT_PER_POLL = 5  # searches per poll, so a long list does not flood the trackers
_sending = threading.Lock()  # the user and the waiting list must not send the same movie at the same moment


def check_waiting() -> int:
    """Look for the movies on the waiting list, and download what fits by now (unless the user only wants to know)."""
    if not (cfg.configured and cfg.standalone and qbit_client and MOVIE in libs):
        return 0
    due, now = [], time.time()
    for t in titles(kind=MOVIE, statuses=("waiting",), any_release=True):
        with lock:
            fresh = db.releases_since(conn, t["id"], t["wait_seen"])
        fits = fits_of(t)
        appeared = any(fits(r) and t["wait_tracker"] in ("", r["indexer"]) for r in fresh)
        if appeared or t["wait_checked"] is None or now - t["wait_checked"] > WAIT_EVERY_S:
            due.append((not appeared, t["wait_checked"] or 0, t["id"], t))
    sent = 0
    for *_, t in sorted(due, key=lambda d: d[:3])[:WAIT_PER_POLL]:
        failed, error = search_trackers(t, fresh=True)
        pick = movies.best(release_rows(t), fits_of(t), t["wait_tracker"])
        with _sending:
            with lock:
                state = db.get_title(conn, t["id"])
            if state["status"] != "waiting":  # taken off, or requested, during the search
                continue
            if pick and state["wait_auto"]:
                try:
                    send(t, pick)
                    sent += 1
                    continue
                except qbit.QbitError as e:
                    error = str(e)
            soon = WAIT_EVERY_S - WAIT_RETRY_S if failed or error else 0
            with lock:
                db.waited(conn, t["id"], time.time() - soon, pick and pick["name"], error or None)
    return sent


FOLLOW_PER_POLL = 10  # series searched for in one poll


def due_episodes(t: dict) -> list[str]:
    """Episodes of a followed series that aired since it is followed, and never came. Raises TmdbError."""
    lib, today = libs[SERIES], (date.today() + timedelta(days=1)).isoformat()  # tomorrow's: time zones
    aired = [s for s in lib.seasons(t["tmdb_id"]) if s["n"] and s["date"] and s["date"] <= today]
    codes = []
    for s in aired:
        if s["date"] >= t["followed"] or s is aired[0]:  # the running season, and any that has started since
            codes += [f"S{s['n']:02d}E{e['n']:02d}" for e in lib.episodes(t["tmdb_id"], s["n"]) if t["followed"] <= e["date"] <= today]
    with lock:
        past = db.settled(conn, t["id"])
    return sorted(set(codes) - past - have_eps(t).keys() - coming_of(t["id"]))


def check_followed() -> int:
    """Fetch the new episodes of the followed series (or, where that is switched off, note what has appeared)."""
    if not (cfg.configured and cfg.standalone and qbit_client and SERIES in libs):
        return 0
    todo, now = [], time.time()
    for t in titles(kind=SERIES, statuses=VISIBLE, any_release=True, followed=True):
        if not t["tmdb_id"]:
            continue
        try:
            due = due_episodes(t)
        except movies.TmdbError as e:
            log.warning("followed series: %s", e)
            break
        if not due:
            if t["wait_found"] or t["wait_note"]:
                with lock:
                    db.waited(conn, t["id"], None, None, None)
            continue
        with lock:
            fresh = db.releases_since(conn, t["id"], t["wait_seen"])
        marks = {*due, *(c[:3] for c in due)}
        fits = fits_of(t)
        appeared = any(fits(r) and marks & set(r["episodes"].split(",")) for r in fresh)
        if appeared or t["wait_checked"] is None or now - t["wait_checked"] > WAIT_EVERY_S:
            todo.append((not appeared, t["wait_checked"] or 0, t["id"], t))
    sent = 0
    for *_, t in sorted(todo, key=lambda d: d[:3])[:FOLLOW_PER_POLL]:
        failed, errors, found = [], [], []
        try:
            for season in sorted({int(c[1:3]) for c in due_episodes(t)}):
                failed += search_show(t, season, fresh=True)
            with _sending:
                with lock:
                    state = db.get_title(conn, t["id"])
                if not state["followed"] or state["status"] == "hidden":  # during the search
                    continue
                due = due_episodes(t)  # what the user has not sent meanwhile
                offered = {c for r in release_rows(t) if r["fits"] and r["peers"] for c in r["episodes"].split(",")}
                due = [c for c in due if c in offered or c[:3] in offered]
                for season in sorted({int(c[1:3]) for c in due}):
                    codes = [c for c in due if int(c[1:3]) == season]
                    if state["wait_auto"]:
                        got, error = get_episodes(t, season, codes, False, "")
                        sent += len(got)
                        errors += [error] if error else []
                        codes = [c for c in codes if c not in got] if error else []
                    found += codes
        except movies.TmdbError as e:
            errors.append(str(e))
        soon = WAIT_EVERY_S - WAIT_RETRY_S if failed or errors else 0
        with lock:
            db.waited(conn, t["id"], time.time() - soon, ",".join(found) or None, "; ".join(dict.fromkeys(errors)) or None)
    return sent


def add_news(t: dict) -> dict:
    """Fill `new_eps` of a followed series: what is missing and can be downloaded, because it came up since it is followed
    (also of episodes aired earlier: a translation often comes later), or because the last search saw it."""
    with lock:
        offers, past = db.fresh_offers(conn, t["id"], t["followed"]), db.settled(conn, t["id"])
    fits = fits_of(t)
    codes = {c for r in offers if fits(r) for c in r["episodes"].split(",") if len(c) > 3} | set(filter(None, (t["wait_found"] or "").split(",")))
    codes = codes - past - coming_of(t["id"])
    t["new_eps"] = sorted(codes - have_eps(t).keys()) if codes else []
    return t


def followed_shows() -> list[dict]:
    return [add_news(t) for t in titles(kind=SERIES, statuses=VISIBLE, any_release=True, followed=True)]


def found_count() -> int:
    """Movies on the waiting list that can be downloaded now, but only by the user."""
    with lock:
        return conn.execute("SELECT COUNT(*) FROM titles WHERE status = 'waiting' AND wait_found IS NOT NULL").fetchone()[0]


templates.env.globals["found_count"] = found_count  # rendered outside `lock`


@app.post("/titles/{title_id}/wait", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def wait_auto(request: Request, title_id: int, auto: int = Form(...)):
    """Waiting list: download by itself, or only show that it has appeared."""
    with lock:
        conn.execute("UPDATE titles SET wait_auto = ?, wait_checked = NULL WHERE id = ? AND status = 'waiting'",
                     (int(bool(auto)), title_id))
        conn.commit()
    return _render(request, title_id, "detail")


@app.post("/titles/{title_id}/wish", dependencies=[Depends(needs_own)])
def set_wish(title_id: int, res: str = Form("default"), lang: str = Form("default")):
    """The title's own quality and language; "default" = as on the settings page ("any" and not "": an empty
    form field counts as a missing one). The next poll searches with it."""
    if res not in ("default", *map(str, RESOLUTIONS)) or lang not in ("default", "any", *langs.LANGS):
        raise HTTPException(400)
    with lock:
        if db.get_title(conn, title_id) is None:
            raise HTTPException(404)
        conn.execute("UPDATE titles SET want_res = ?, want_lang = ?, wait_checked = NULL, wait_found = NULL WHERE id = ?",
                     (None if res == "default" else int(res), {"default": None, "any": ""}.get(lang, lang), title_id))
        conn.commit()
    return Response(headers={"HX-Refresh": "true"})


def request_own(request: Request, t: dict, view: str):
    """Kérés in standalone mode: search, then download the best release (of the selected tracker, if any).
    When there is none yet, the movie goes on the waiting list."""
    if not qbit_client:
        return _render(request, t["id"], view, error="Nincs beállítva a letöltő (Beállítások).")
    tracker = current_tracker(request)
    failed, error = search_trackers(t, fresh=t["status"] == "waiting")
    pick = movies.best(release_rows(t), fits_of(t), tracker)
    with _sending:
        with lock:
            status = db.get_title(conn, t["id"])["status"]
        if status in ("requested", "have"):  # the waiting list was faster
            error = ""
        elif pick:
            try:
                send(t, pick)
            except qbit.QbitError as e:
                error = f"Sikertelen: {e}."
        elif not error:
            with lock:
                db.wait_for(conn, t["id"], tracker, time.time() - (WAIT_EVERY_S - WAIT_RETRY_S if failed else 0))
    return _render(request, t["id"], view, error=error)


def _removable(t: dict) -> dict:
    """What the Törlés dialog of a movie shows, as things are now."""
    with lock:
        paths = [f["path"] for f in db.imports_of(conn, t["id"])]
    paths = list(dict.fromkeys([f["path"] for f in (on_disk_item(t["ext_id"]) or {}).get("files", [])] + paths))
    items, problem = [], ""
    try:
        items = qbit_client.everything() if qbit_client else []
    except qbit.QbitError as e:
        problem = str(e)
    if not qbit_client:
        problem = "nincs beállítva a letöltő"
    files = remover.look(paths, items, cfg.movie_folder, cfg.qbit_folder)
    known = {d["hash"] for f in files for d in f["downloads"] + f["kept"]}
    running = [i for i in items if (i["kind"], i["ours"]) == (MOVIE, t["ext_id"]) and i["hash"] not in known]
    return {"files": files, "running": running, "client_error": problem, "frees": sum(f["frees"] for f in files)}


def _own_movie(title_id: int) -> dict:
    found = titles_any_res(title_id)
    if not found or found[0]["kind"] != MOVIE:
        raise HTTPException(404)
    return found[0]


def gigabytes(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 5e7 else f"{size / 1e6:.0f} MB"


templates.env.filters["gb"] = gigabytes
templates.env.filters["days"] = lambda days: f"{int(days)} napja" if days >= 1 else f"{int(days * 24)} órája"


def _show_removable(t: dict, codes: list[str]) -> dict:
    """The same for a series: these episodes, or all of it when none is named."""
    paths: dict[str, set[str]] = {}
    for i in (i for items in list(_media_shows.values()) for i in items if i["ext_id"] == t["tmdb_id"]):
        for code, files in i["paths"].items():
            for path in files:
                paths.setdefault(path, set()).add(code)
    with lock:
        for path, code in db.own_paths(conn, t["id"]):
            paths.setdefault(path, set()).add(code)
        grabs = {g["hash"]: g for g in db.grabs_of(conn, t["id"])}
    wanted = set(codes) or {c for held in paths.values() for c in held} | {c for g in grabs.values() for c in g["codes"]}
    items, problem = [], "" if qbit_client else "nincs beállítva a letöltő"
    try:
        items = qbit_client.everything() if qbit_client else []
    except qbit.QbitError as e:
        problem = str(e)
    mine = {p: held for p, held in sorted(paths.items(), key=lambda i: (min(i[1]), i[0])) if held & wanted}
    files = remover.look([p for p, held in mine.items() if held <= wanted], items, cfg.show_folder, cfg.qbit_folder, together=True)
    files += [{"id": "", "path": p, "why": f"ez a fájl más részt is tartalmaz: {', '.join(sorted(held - wanted))}. Jelöld ki azt is", "downloads": [], "kept": []}
              for p, held in mine.items() if not held <= wanted]
    for f in files:
        f["codes"] = sorted(mine[f["path"]])
        f["name"] = os.path.relpath(f["path"], cfg.show_folder) if f["id"] else f["path"]
    good = {c for f in files if f["id"] for c in f["codes"]}
    files = [f for f in files if f["id"] or not set(f["codes"]) <= good]  # another player knows the same file by another path
    known = {d["hash"] for f in files for d in f["downloads"] + f["kept"]}
    running, staying = [], {d["hash"]: d for f in files for d in f["kept"]}
    for i in items:
        g = grabs.get(i["hash"])
        if g and i["hash"] not in known and (not codes or wanted & set(g["codes"])):
            if set(g["codes"]) <= wanted and remover.only_this(i, cfg.qbit_folder):
                running.append(i)
            else:
                staying[i["hash"]] = i
    gone = {d["hash"]: d for f in files for d in f["downloads"]} | {d["hash"]: d for d in running}
    seen = hashlib.sha256(repr((sorted(f["path"] + f["id"] for f in files if f["id"]), sorted(gone))).encode()).hexdigest()
    return {"files": files, "running": running, "staying": list(staying.values()), "gone": list(gone.values()), "client_error": problem, "seen": seen,
            "frees": sum(f["frees"] for f in files if f["id"]), "size": sum(f["size"] for f in files if f["id"]),
            "library_frees": sum(f["size"] for f in files if f["id"] and f["links"] == 1), "short_shared": [d for d in gone.values() if d["days"] < remover.SHORT_DAYS]}


def _delete_show(request: Request, t: dict, codes: list[str], mode: str, seen: str):
    """As delete_movie, for the named episodes or the whole series; deletes only what the dialog has shown (`seen`)."""
    say = lambda **ctx: templates.TemplateResponse(request, "remove_show.html", {"t": t, "codes": codes, "mode": mode, "what": shows.span(codes) if codes else "", **ctx})
    if mode == "list" and not codes:
        with lock:
            db.follow(conn, t["id"], False)
            db.set_status(conn, t["id"], "hidden")
        return say(done="Lekerült a listáidról", lines=["Az Elrejtve lapon van, onnan visszaállíthatod. Már nem követed. Fájl nem törlődött."])
    with _sending, _importing:
        now = _show_removable(t, codes)
        files = [f for f in now["files"] if f["id"]]
        error = ("Válaszd ki, honnan törlődjön." if mode not in ("library", "all") else
                 f"{now['client_error']}. Semmit nem töröltem." if mode == "all" and now["client_error"] else
                 "Közben megváltozott valami, semmit nem töröltem. Nézd át újra." if seen != now["seen"] else
                 "" if files or mode == "all" and now["running"] else "Itt nincs mit törölni.")
        if error:
            return say(error=error, **now)
        gone = now["gone"] if mode == "all" else []
        if gone:
            try:
                qbit_client.remove([d["hash"] for d in gone])
            except qbit.QbitError as e:
                return say(error=f"{str(e)[:1].upper()}{str(e)[1:]}. A médiatárból semmit nem töröltem.", **_show_removable(t, codes))
            for d in gone:
                log.info("deleted from the download client by the user: %s", d["name"])
        deleted, failed = [], []
        for f in files:
            try:
                remover.delete_files(f, cfg.show_folder)
                deleted.append(f)
                log.info("deleted by the user: %s", f["path"])
            except OSError as e:
                failed.append(f"Nem sikerült törölni: {f['name']} ({e.strerror})")
        _forget_episodes(t, deleted, gone, not codes)
    lines = [f"A médiatárból törölve: {len(deleted)} rész-fájl."] if deleted else []
    lines += [f"A letöltőből törölve: {d['name']}" for d in gone] + failed
    freed = sum(f["frees"] if mode == "all" else f["size"] if f["links"] == 1 else 0 for f in deleted)
    lines += [f"Felszabadult: {gigabytes(freed)}."] if freed else ["Hely nem szabadult fel, mert a fájlok máshol még megvannak."] if deleted else []
    lines += ["Már nem követed a sorozatot."] if t["followed"] and not codes else []
    return say(done="Nem minden sikerült" if failed else "Törölve", lines=lines)


def _forget_episodes(t: dict, deleted: list[dict], gone: list[dict], whole: bool) -> None:
    global _collection
    paths = {f["path"] for f in deleted}
    for name, items in list(_media_shows.items()):
        _media_shows[name] = media.shows_without_gone(items, lambda path: path in paths)
    _collection = [i for i in _collection if i["kind"] != SERIES] + media.shows_without_gone([i for i in _collection if i["kind"] == SERIES], lambda path: path in paths)
    _collection.sort(key=lambda i: i["added"], reverse=True)
    with lock:
        if whole:
            db.follow(conn, t["id"], False)
        db.episodes_deleted(conn, t["id"], {c for f in deleted for c in f["codes"]}, paths, {d["hash"] for d in gone})
        db.sync_shows(conn, {i["ext_id"] for i in _collection if i["kind"] == SERIES}, lambda path: path not in paths)
    _after_deletion(bool(paths))


@app.get("/titles/{title_id}/delete", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def delete_dialog(request: Request, title_id: int, code: list[str] = Query([])):
    found = titles_any_res(title_id)
    if found and found[0]["kind"] == SERIES:
        t = _own_show(title_id)
        return templates.TemplateResponse(request, "remove_show.html", {"t": t, **_show_removable(t, code), "codes": sorted(code), "what": shows.span(sorted(code)) if code else ""})
    t = _own_movie(title_id)
    return templates.TemplateResponse(request, "remove.html", {"t": t, **_removable(t), "picked": [], "short": remover.SHORT_DAYS})


@app.post("/titles/{title_id}/delete", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def delete_movie(request: Request, title_id: int, mode: str = Form(""), pick: list[str] = Form([]), code: list[str] = Form([]), seen: str = Form("")):
    """Törlés: list = only hidden, library = the files among the movies, all = the downloads with their files too. Only what was
    ticked, and only while it is still the same file. The client comes first: when it refuses, nothing has been deleted."""
    found = titles_any_res(title_id)
    if found and found[0]["kind"] == SERIES:
        return _delete_show(request, _own_show(title_id), sorted(code), mode, seen)
    t = _own_movie(title_id)
    say = lambda **ctx: templates.TemplateResponse(request, "remove.html", {"t": t, "short": remover.SHORT_DAYS, "picked": pick, "mode": mode, **ctx})
    if mode == "list":
        with lock:
            db.set_status(conn, title_id, "hidden")
        return say(done="Lekerült a listáidról", lines=["Az Elrejtve lapon van, onnan visszaállíthatod. Fájl nem törlődött."])
    with _sending, _importing:  # nothing may be put in place, or sent, meanwhile
        now = _removable(t)
        files = [f for f in now["files"] if f["id"] and f["id"] in pick]
        running = [d for d in now["running"] if f"dl:{d['hash']}" in pick] if mode == "all" else []
        error = ("Válaszd ki, honnan törlődjön." if mode not in ("library", "all") else
                 f"{now['client_error']}. Semmit nem töröltem." if mode == "all" and now["client_error"] else
                 "" if files or running else "Jelöld ki, mit töröljek (vagy közben megváltozott: nézd meg újra).")
        if error:
            return say(error=error, **now)
        gone = list({d["hash"]: d for d in [d for f in files for d in f["downloads"]] + running}.values()) if mode == "all" else []
        if gone:
            try:
                qbit_client.remove([d["hash"] for d in gone])
            except qbit.QbitError as e:
                return say(error=f"{str(e)[:1].upper()}{str(e)[1:]}. A médiatárból semmit nem töröltem.", **_removable(t))
            for d in gone:
                log.info("deleted from the download client by the user: %s", d["name"])
        deleted, failed = [], []
        for f in files:
            try:
                remover.delete_files(f, cfg.movie_folder)
                deleted.append(f)
                log.info("deleted by the user: %s", f["path"])
            except OSError as e:
                failed.append(f"Nem sikerült törölni: {f['path']} ({e.strerror})")
        _forget_files(t, {f["path"] for f in deleted}, gone, [d for d in now["running"] if d not in running])
    freed = sum(f["frees"] if mode == "all" else f["size"] if f["links"] == 1 else 0 for f in deleted)
    lines = [f"A médiatárból törölve: {f['path']}" for f in deleted] + [f"A letöltőből törölve: {d['name']}" for d in gone] + failed
    lines += [f"Felszabadult: {gigabytes(freed)}."] if freed else ["Hely nem szabadult fel, mert a fájl máshol még megvan."] if deleted else []
    return say(done="Nem minden sikerült" if failed else "Törölve", lines=lines)


def _forget_files(t: dict, paths: set[str], gone: list[dict], coming: list[dict]) -> None:
    """Our own records and lists after a deletion, without waiting for the players' next scan."""
    global _collection
    for name, items in list(_media.items()):
        _media[name] = media.without_gone(items, lambda path: path in paths)
    _collection = media.without_gone(_collection, lambda path: path in paths)
    with lock:
        ours = [f["res"] for f in db.imports_of(conn, t["id"]) if f["path"] not in paths]
        left = [f["res"] or 0 for f in (on_disk_item(t["ext_id"]) or {}).get("files", [])] + ours
        db.movie_deleted(conn, t["id"], paths, gone, max(left, default=None), t["status"] == "requested" and bool(coming))
    _after_deletion(bool(paths))


def _after_deletion(files_too: bool) -> None:
    _play_links.clear()
    _deleted.set()
    for p in players if files_too else ():
        try:
            p.refresh()
        except Exception as e:  # it notices at its next scan
            log.warning("%s was not told about the deletion: %s", p.label, type(e).__name__)


@app.get("/titles/{title_id}/progress", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def progress(request: Request, title_id: int):
    """The movie's download, refreshed by the page while it runs."""
    found = titles_any_res(title_id)
    if not found:
        raise HTTPException(404)
    if found[0]["status"] != "requested":  # it is in place (or gone): show the page anew
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    return templates.TemplateResponse(request, "progress.html", {"t": found[0]})


@app.post("/titles/{title_id}/import", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def import_again(request: Request, title_id: int):
    """Újra: forget why the import failed and try it now."""
    with lock:
        conn.execute("DELETE FROM imports WHERE title_id = ? AND path IS NULL", (title_id,))
        conn.execute("UPDATE grabs SET error = NULL WHERE title_id = ?", (title_id,))
        conn.commit()
    import_finished()
    if (titles_any_res(title_id) or [{}])[0].get("kind") == SERIES:
        return _render(request, title_id, "detail")
    return progress(request, title_id)


@app.get("/titles/{title_id}/releases", dependencies=[Depends(needs_own)], response_class=HTMLResponse)
def search_releases(request: Request, title_id: int, fresh: int = 0):
    """Lazy-loaded on a movie's page: search every watched tracker for it, then show all its releases."""
    found = titles_any_res(title_id)
    if not found or found[0]["kind"] != MOVIE or MOVIE not in libs:
        raise HTTPException(404)
    t = found[0]
    failed, error = search_trackers(t, bool(fresh))
    return templates.TemplateResponse(request, "releases.html", {
        "t": t, **shown_releases(request, t), "failed_trackers": failed, "error": error, "searched": True})


@app.get("/title/{title_id}", response_class=HTMLResponse)
def detail(request: Request, title_id: int):
    found = titles_any_res(title_id)
    if not found:
        raise HTTPException(404)
    t = found[0]
    if cfg.standalone and t["followed"] and t["tmdb_id"]:
        add_news(t)
    table = shown_releases(request, t)
    disk, sources = None, []
    if t["status"] in IN_LIBRARY and not cfg.standalone:
        try:
            disk = library.details(libs[t["kind"]], t["ext_id"])
        except Exception as e:
            log.warning("library details failed for %s: %s", t["title"], e)
        sources = next((i["trackers"] for i in _collection if (i["kind"], i["ext_id"]) == (t["kind"], t["ext_id"])), [])
    if cfg.standalone and t["kind"] == MOVIE:
        with lock:
            files = db.imports_of(conn, title_id)
        mine = on_disk_item(t["ext_id"])
        disk = ({"file": mine["files"][0], "path": mine["files"][0]["path"], "more": mine["files"][1:]} if mine
                else own_disk(files[0]) if files else None)
        with lock:
            sources = sorted({r[0] for r in conn.execute("SELECT indexer FROM releases WHERE title_id = ? AND sent = 1", (title_id,))}) if disk else []
    arr_link = None
    if disk and disk.get("slug"):
        base, path = (cfg.radarr_url, "movie") if t["kind"] == MOVIE else (cfg.sonarr_url, "series")
        arr_link = f"{browser_url(base, request.url.hostname)}/{path}/{disk['slug']}"
    return page(request, "detail.html", {"t": t, **table, "page": t["kind"], "disk": disk,
                                         "sources": sources, "arr_link": arr_link})


@app.get("/nfo", response_class=HTMLResponse)
def release_nfo(request: Request, guid: str, i: int = 0):
    """Quality labels of one release, read from its NFO on the tracker once and kept in the database."""
    with lock:
        row = db.release(conn, guid)
    if not row:
        raise HTTPException(404)
    r = dict(row)
    if r["nfo"] is None:
        text = nfo.fetch(r["info_url"], r["indexer"], cfg.nfo_urls.get(r["indexer"].lower()))
        if text is not None:  # None = cannot read it now: the next page load tries again
            with lock:
                r["resolution"] = db.set_nfo(conn, guid, text)
        r["nfo"] = text
    info = nfo.parse(r["nfo"]) if r["nfo"] else {}
    r["labels"], r["rate"] = (nfo.labels(info) if info else []), nfo.video_rate(info)
    return templates.TemplateResponse(request, "nfo.html", {"r": r, "failed": r["nfo"] is None, "i": i, "fresh": True})


@app.get("/titles/{title_id}/play", response_class=HTMLResponse)
def play_link(request: Request, title_id: int):
    """Lazy-loaded on the detail page of a title on disk: a button for each player that has it."""
    with lock:
        t = db.get_title(conn, title_id)
    if t is None:
        raise HTTPException(404)
    item = json.loads(t["lookup_json"])
    ids = {"imdb": t["imdb"], "tmdb": item.get("tmdbId"), "tvdb": item.get("tvdbId")}
    return "".join(_play_button(p, t, ids, request.url.hostname) for p in players)


def _play_button(p, t, ids: dict, host: str | None) -> str:
    hit = _play_links.get((t["id"], p.name))
    if not hit or time.time() - hit[0] > 600:
        try:
            item_id = p.find(t["kind"], db.display_name(t["title"], t["year"]), ids)
            link = p.web_link(item_id, p.server_id(), browser_url(p.url, host)) if item_id else ""
        except Exception as e:
            log.warning("%s lookup failed for %s: %s", p.label, t["title"], type(e).__name__)
            return ""  # not cached: tried again on the next page load
        hit = _play_links[t["id"], p.name] = (time.time(), link)
    if not hit[1]:
        return ""
    return (f'<a class="btn play" href="{html.escape(hit[1])}" target="_blank" rel="noopener" title="Megnyitja a '
            f'{p.inside}, ott a lejátszás gombbal indul"><svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z" '
            f'fill="currentColor"/></svg>Lejátszás a {p.inside}</a>')


@app.post("/titles/{title_id}/search", dependencies=[Depends(needs_arr)], response_class=HTMLResponse)
def search_upgrade(title_id: int):
    """Jobb minőség keresése: Radarr searches the movie again and upgrades it if its profile allows."""
    with lock:
        t = db.get_title(conn, title_id)
    if t is None or t["kind"] != MOVIE or not t["arr_id"]:
        raise HTTPException(404)
    try:
        libs[MOVIE].post("/api/v3/command", {"name": "MoviesSearch", "movieIds": [t["arr_id"]]})
    except Exception as e:
        return f'<span class="err">{html.escape(str(e))[:160]}</span>'
    log.info("upgrade search started for %s", t["title"])
    return '<span class="tag requested">keresés elindítva</span>'


def titles_any_res(title_id: int) -> list[dict]:
    with lock:
        return db.query_titles(conn, 0, title_id=title_id)


@app.get("/media", response_class=HTMLResponse)
def media_page(request: Request, kind: str = ""):
    """All of the library, or ?kind= only the movies or the series of it."""
    return page(request, "media.html", {"page": "media", "mine": my_media(request, None), "only": kind if kind in (MOVIE, SERIES) else ""})


@app.get("/{name}", response_class=HTMLResponse)
def grid(request: Request, name: str):
    if name not in PAGES:
        raise HTTPException(404)
    if name == "episodes" and cfg.standalone:  # part of Letöltésre vár there
        return RedirectResponse("/requests", status_code=303)
    heading, kind, statuses, filterable, only_new = PAGES[name]
    tr = current_tracker(request) if filterable else ""
    items = titles(kind=kind, statuses=statuses, tracker=tr,
                   any_release=cfg.standalone and name in ("requests", "hidden"))
    if only_new:
        items = [t for t in items if t["new_eps"]]
    # "összes →" on Felfedezés opens the full list only; the sidebar entry shows Saját média above it
    full_list = bool(request.query_params.get("osszes"))
    mine = my_media(request, kind) if name in ("movies", "series") and not full_list else None
    if name == "requests" and cfg.standalone:
        news = [t for t in followed_shows() if t["new_eps"]]
        with lock:
            arrived = db.arrived(conn)
        return page(request, "requests.html", {"page": name, "heading": heading, "news": news, "arrived": arrived, "films": awaited(MOVIE),
                                               "series": [t for t in awaited(SERIES) if t["id"] not in {n["id"] for n in news}]})
    return page(request, "grid.html", {"heading": heading, "filterable": filterable, "page": name,
                                       "titles": items, "mine": mine})


def _render(request: Request, title_id: int, view: str, error: str = ""):
    t = titles_any_res(title_id)
    if not t:
        raise HTTPException(404)
    if cfg.standalone and t[0]["followed"] and t[0]["tmdb_id"]:
        add_news(t[0])
    tpl = "detail_actions.html" if view == "detail" else "card.html"
    return templates.TemplateResponse(
        request, tpl, {"t": t[0], "error": error, "tracker": current_tracker(request)})


def _target(kind: str):
    if kind == MOVIE:
        return libs[MOVIE], cfg.radarr_profile, cfg.radarr_root, "all"
    return libs[SERIES], cfg.sonarr_profile, cfg.sonarr_root, cfg.sonarr_monitor


@app.post("/titles/{title_id}/request", response_class=HTMLResponse)
def request_title(request: Request, title_id: int, view: str = "card"):
    """Kérés. No tracker selected: add and let Radarr/Sonarr search everywhere.
    Tracker selected: add without search, then grab the best approved release from that tracker."""
    with lock:
        t = db.get_title(conn, title_id)
    if t is None:
        raise HTTPException(404)
    if t["status"] in ("requested", "have"):
        return _render(request, title_id, view)
    if cfg.standalone:
        if t["kind"] != MOVIE or MOVIE not in libs:
            raise HTTPException(404)
        return request_own(request, titles_any_res(title_id)[0], view)
    if t["kind"] == SERIES:  # a series can be huge: only the seasons/episodes picked on its page download
        return go(request, f"/title/{title_id}#seasons")
    tracker = current_tracker(request)
    lib, profile, root, monitor = _target(t["kind"])
    note = ""
    try:
        if not tracker:
            existing = lib.find(t["ext_id"])
            if not existing:
                lib.add(json.loads(t["lookup_json"]), profile, root, monitor)
        else:
            arr_id = grab.ensure_in_library(lib, t, profile, root, monitor)
            picks = grab.best_from_tracker(lib, arr_id, tracker, set())
            for r in picks:
                lib.grab(r)
            log.info("requested %s from %s: %s", t["title"], tracker, [r["title"] for r in picks])
            if not picks:
                note = f"Nincs elfogadható {tracker}-kiadás. Hozzáadva, a {'Radarr' if t['kind'] == MOVIE else 'Sonarr'} figyeli."
    except Exception as e:
        log.warning("request failed for %s: %s", t["title"], e)
        return _render(request, title_id, view, error=f"Sikertelen kérés: {e}")
    with lock:
        db.set_status(conn, title_id, "requested")
    resync(title_id)
    return _render(request, title_id, view, error=note)


def resync(title_id: int) -> None:
    """Refresh one title's library state right after we changed it in Radarr/Sonarr."""
    try:
        with lock:
            library.sync(conn, libs, only_id=title_id)
    except Exception as e:
        log.warning("resync failed for %s: %s", title_id, e)


def get_news(request: Request, title_id: int):
    """The same button in standalone mode."""
    t, errors = add_news(_own_show(title_id)) if _own_show(title_id)["followed"] else {"new_eps": []}, []
    try:
        for season in sorted({int(c[1:3]) for c in t["new_eps"]}):
            search_show(t, season)
            with _sending:
                codes = [c for c in t["new_eps"] if int(c[1:3]) == season and c not in coming_of(title_id)]
                errors.append(get_episodes(t, season, codes, False, "")[1] if codes else "")
    except movies.TmdbError as e:
        errors.append(str(e))
    error = "; ".join(dict.fromkeys(filter(None, errors)))
    return _render(request, title_id, "card", error=error and f"Sikertelen: {error}")


@app.post("/titles/{title_id}/episodes", response_class=HTMLResponse)
def grab_new_episodes(request: Request, title_id: int):
    """Card button on series with new episodes: grab what covers them (selected tracker, or any)."""
    if cfg.standalone:
        return get_news(request, title_id)
    found = titles(title_id=title_id, tracker=current_tracker(request))
    if not found or not found[0]["new_eps"]:
        return _render(request, title_id, "card")
    t = found[0]
    try:
        picks = grab.new_episode_picks(libs[SERIES], t["arr_id"], current_tracker(request), t["new_eps"])
        for r in picks:
            libs[SERIES].grab(r)
    except Exception as e:
        log.warning("episode grab failed for %s: %s", t["title"], e)
        return _render(request, title_id, "card", error=f"Sikertelen: {e}")
    log.info("grabbed new episodes of %s: %s", t["title"], [r["title"] for r in picks])
    resync(title_id)
    note = "" if picks else "A Sonarr egyik kiadást sem fogadta el (profil/nyelv)."
    return _render(request, title_id, "card", error=note)


@app.post("/titles/{title_id}/grab", response_class=HTMLResponse)
def grab_release(title_id: int, guid: str = Form(...), season: str = Form("")):
    """Letöltés gomb on the detail page: exactly this release."""
    with lock:
        t = db.get_title(conn, title_id)
        rel = db.release(conn, guid)
    if t is None or rel is None or rel["title_id"] != title_id:
        raise HTTPException(404)
    if cfg.standalone:
        if t["kind"] not in libs:
            raise HTTPException(404)
        try:
            if t["kind"] == SERIES:  # on the page of a season only that season of a bigger pack
                with _sending:
                    send_show(_own_show(title_id), dict(rel), shows.whole(int(season)) if season.isdigit() and "," in rel["episodes"] and "E" not in rel["episodes"] else None)
            else:
                send(titles_any_res(title_id)[0], dict(rel))
        except qbit.QbitError as e:
            return f'<span class="err">{html.escape(str(e))}</span>'
        return HTMLResponse('<span class="tag requested">elküldve</span>', headers={"HX-Refresh": "true"})
    lib, profile, root, monitor = _target(t["kind"])
    try:
        arr_id = grab.ensure_in_library(lib, t, profile, root, monitor)
        grab.grab_exact(lib, arr_id, rel)
    except Exception as e:
        log.warning("grab failed for %s: %s", rel["name"], e)
        return f'<span class="err">{html.escape(str(e))[:160]}</span>'
    log.info("grabbed exact release %s", rel["name"])
    if t["status"] != "have":
        with lock:
            db.set_status(conn, title_id, "requested")
    resync(title_id)
    return '<span class="tag requested">elküldve</span>'


_season_cache: dict[int, tuple[float, list[dict]]] = {}  # title id -> (time, tracker search results)
SEASON_CACHE_S = 600


def season_releases(t: dict) -> list[dict]:
    """Tracker releases of every season of a series; cached for 10 minutes (a full search takes ~20 s)."""
    hit = _season_cache.get(t["id"])
    if hit and time.monotonic() - hit[0] < SEASON_CACHE_S:
        return with_nfo_res(hit[1])
    with lock:
        item = json.loads(db.get_title(conn, t["id"])["lookup_json"])
    numbers = [s["seasonNumber"] for s in item.get("seasons", []) if s.get("seasonNumber")]
    found = prowlarr.search_seasons(t["title"], numbers, cfg.indexer_ids)
    _season_cache[t["id"]] = (time.monotonic(), found)
    return with_nfo_res(found)


def with_nfo_res(found: list[dict]) -> list[dict]:
    """Season search results, each with the NFO's resolution (`nfo_res`) when we stored its NFO."""
    with lock:
        known = db.nfo_resolutions(conn, [r.get("guid") for r in found])
    return [dict(r, nfo_res=known[r["guid"]]) if r.get("guid") in known else r for r in found]


def _season_view(request: Request, t: dict, message: str = "", error: str = ""):
    tracker = current_tracker(request)
    lib = libs[SERIES]
    found = season_releases(t)
    library_eps = None
    if t.get("arr_id"):
        queue = lib.get("/api/v3/queue", pageSize=1000).get("records", [])
        queued = {r.get("episodeId") for r in queue}
        library_eps = [dict(e, queued=e["id"] in queued) for e in lib.episodes(t["arr_id"])]
    view = seasons.availability(found, t, cfg.min_resolution, cfg.language, tracker, library_eps)
    return templates.TemplateResponse(request, "seasons.html", {
        "t": t, "seasons": view, "tracker": tracker, "message": message, "error": error})


@app.get("/titles/{title_id}/seasons", dependencies=[Depends(needs_arr)], response_class=HTMLResponse)
def season_view(request: Request, title_id: int):
    """Lazy-loaded block on a series' detail page: every season/episode on offer."""
    found = titles_any_res(title_id)
    if not found or found[0]["kind"] != SERIES:
        raise HTTPException(404)
    try:
        return _season_view(request, found[0])
    except Exception as e:
        log.warning("season view failed for %s: %s", found[0]["title"], e)
        return f'<div class="err">A trackerek keresése nem sikerült: {html.escape(str(e))[:160]}</div>'


@app.post("/titles/{title_id}/seasons/grab", dependencies=[Depends(needs_arr)], response_class=HTMLResponse)
async def season_grab(request: Request, title_id: int):
    """Download the chosen whole seasons (season=N, or season_from=N|tracker for one tracker's pack)
    and/or episodes (ep=S01E02)."""
    form = await request.form()
    chosen_seasons = {int(v) for v in form.getlist("season") if str(v).isdigit()}
    chosen_eps = {str(v) for v in form.getlist("ep") if len(str(v)) == 6}
    season_from = str(form.get("season_from", ""))
    pinned: tuple[int, str] | None = None  # (season, tracker) the user picked for a whole season
    if "|" in season_from and season_from.split("|", 1)[0].isdigit():
        n, tr = season_from.split("|", 1)
        pinned = (int(n), tr)
    with lock:
        t = db.get_title(conn, title_id)
    if t is None or t["kind"] != SERIES:
        raise HTTPException(404)
    if not chosen_seasons and not chosen_eps and not pinned:
        return _season_view(request, titles_any_res(title_id)[0], error="Nincs kijelölve semmi.")
    tracker = current_tracker(request)
    pinned_season = pinned[0] if pinned else None
    other_seasons = chosen_seasons - {pinned_season}
    other_eps = {c for c in chosen_eps if int(c[1:3]) != pinned_season}  # the pinned pack covers its own

    found = season_releases(dict(t))

    def fallback(tr: str):
        return lambda code: seasons.candidates(found, dict(t), cfg.min_resolution, cfg.language, tr, code)

    def run() -> list[dict]:
        picks = []
        if pinned:
            picks += grab.request_selection(libs[SERIES], t, pinned[1], {pinned_season}, set(),
                                            cfg.sonarr_profile, cfg.sonarr_root, fallback=fallback(pinned[1]))
        if other_seasons or other_eps:
            picks += grab.request_selection(libs[SERIES], t, tracker, other_seasons, other_eps,
                                            cfg.sonarr_profile, cfg.sonarr_root, fallback=fallback(tracker))
        return picks

    try:
        import anyio
        picks = await anyio.to_thread.run_sync(run)
    except Exception as e:
        log.warning("season grab failed for %s: %s", t["title"], e)
        return _season_view(request, titles_any_res(title_id)[0], error=f"Sikertelen: {e}")
    log.info("season grab %s pinned=%s seasons=%s eps=%s -> %s", t["title"], pinned, sorted(other_seasons),
             sorted(other_eps), [r["title"] for r in picks])
    if t["status"] == "new":
        with lock:
            db.set_status(conn, title_id, "requested")
    resync(title_id)
    msg = (f"Elküldve a Sonarrnak: {len(picks)} kiadás." if picks else
           "A Sonarr egyik kiadást sem fogadta el (profil/nyelv). A kijelölt részeket figyeli, később tölti.")
    return _season_view(request, titles_any_res(title_id)[0], message=msg)


@app.post("/titles/{title_id}/{status}", response_class=HTMLResponse)
def set_status(request: Request, title_id: int, status: str, view: str = "card"):
    if status not in ("hidden", "new"):
        raise HTTPException(400)
    with lock:
        db.set_status(conn, title_id, status)
    return _render(request, title_id, view)


@app.post("/refresh", response_class=HTMLResponse)
def refresh():
    s = poll_once()
    return f"{s['new']} új kiadás, {s['matched']} párosítva"
