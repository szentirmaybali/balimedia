import hmac
import html
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, config, db, detect, grab, ingest, jellyfin, langs, library, nfo, seasons, tmdb, trackers
from . import arr
from .arr import MOVIE, SERIES, Library, Prowlarr

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("balimedia")

conn = db.connect(config.db_path())
lock = threading.Lock()  # one sqlite connection shared by poller and web
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["short"] = lambda name: cfg.short(name)  # tracker chip on the cards
templates.env.filters["noyear"] = db.display_name  # "The Messengers (2015)" next to its year -> "The Messengers"
STATIC = Path(__file__).parent / "static"
templates.env.globals["css_v"] = int((STATIC / "app.css").stat().st_mtime)  # cache-bust
libs: dict[str, Library] = {}


_play_links: dict[int, tuple[float, str]] = {}  # title id -> (when, Jellyfin link or ''), kept for 10 minutes


def reconfigure() -> None:
    """(Re)build everything that depends on the settings; called at start and after every save."""
    global cfg, prowlarr, session_secret, tmdb_client, jellyfin_client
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
    libs[MOVIE] = Library(MOVIE, cfg.radarr_url, cfg.radarr_key)
    libs[SERIES] = Library(SERIES, cfg.sonarr_url, cfg.sonarr_key)
    tmdb_client = tmdb.Tmdb(cfg.tmdb_key) if cfg.tmdb_key else None
    jellyfin_client = jellyfin.Jellyfin(cfg.jellyfin_url, cfg.jellyfin_key) if cfg.jellyfin_url and cfg.jellyfin_key else None
    _play_links.clear()
    templates.env.globals.update(jellyfin_on=bool(jellyfin_client), min_res=cfg.min_resolution, lang=cfg.language, lang_label=langs.label(cfg.language))


reconfigure()
stop = threading.Event()
wake = threading.Event()  # set to poll now (after a settings save, on shutdown)
VISIBLE = ("new", "requested", "have")

IN_LIBRARY = ("have", "requested")

# Grid pages: path -> (heading, kind, statuses, tracker selector?, only series with new episodes?)
PAGES = {
    "episodes": ("Új részek", SERIES, IN_LIBRARY, True, True),
    "movies": ("Filmek", MOVIE, VISIBLE, True, False),
    "series": ("Sorozatok", SERIES, VISIBLE, True, False),
    "requests": ("Letöltésre vár", None, ("requested",), False, False),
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
        stats = ingest.run(conn, prowlarr, libs, ids, cfg.categories, cfg.language)
    translate()
    if tmdb_client:
        tmdb.fill_status(conn, lock, tmdb_client)
    refresh_collection()
    return stats


def translate() -> None:
    """Overviews in the chosen language from TMDB, when a TMDB key is set and a language is chosen."""
    if tmdb_client and cfg.language:
        tmdb.fill(conn, lock, tmdb_client, cfg.language)


def refresh_collection() -> None:
    global _collection
    try:
        _collection = library.collection(libs)
    except Exception as e:
        log.warning("collection refresh failed: %s", e)


def my_media(request: Request, kind: str | None) -> list[dict]:
    """Library items of one kind (None = both), each linked to its detail page (a library-only title
    gets its row on the first click, via /library/{kind}/{ext_id})."""
    if not _collection:
        refresh_collection()
    with lock:
        known = {(r["kind"], r["ext_id"]): r["id"] for r in conn.execute("SELECT id, kind, ext_id FROM titles")}
    out = []
    for i in _collection:
        if kind and i["kind"] != kind:
            continue
        tid = known.get((i["kind"], i["ext_id"]))
        out.append(dict(i, href=f"/title/{tid}" if tid else f"/library/{i['kind']}/{i['ext_id']}"))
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
            auto_nfo_addresses()
            fill_nfos()
        except Exception:
            log.exception("poll crashed")
        wake.wait(max(cfg.poll_minutes, 5) * 60)
        wake.clear()


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=poller, daemon=True).start()
    yield
    stop.set()
    wake.set()


app = FastAPI(title="balimedia", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
SESSION = "balimedia_session"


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


MONITOR = {"all": "minden rész", "future": "csak a jövőbeli részek", "missing": "hiányzó részek",
           "firstSeason": "első évad", "latestSeason": "legutóbbi évad", "none": "semmi"}
APPS = ("prowlarr", "radarr", "sonarr")


def _options(v: dict) -> dict:
    """Lists the page offers as dropdowns, read live from the apps with the address and key on the page (saved or
    just detected, so a fresh install needs one save). A dead app gives an error text instead."""
    out: dict = {}
    tries = {
        "indexers": lambda: Prowlarr(v["prowlarr_url"], v["prowlarr_key"], timeout=6).indexers(),
        "radarr_profiles": lambda: Library(MOVIE, v["radarr_url"], v["radarr_key"], timeout=6).profiles(),
        "radarr_roots": lambda: Library(MOVIE, v["radarr_url"], v["radarr_key"], timeout=6).root_folders(),
        "sonarr_profiles": lambda: Library(SERIES, v["sonarr_url"], v["sonarr_key"], timeout=6).profiles(),
        "sonarr_roots": lambda: Library(SERIES, v["sonarr_url"], v["sonarr_key"], timeout=6).root_folders(),
        "radarr_indexers": lambda: Library(MOVIE, v["radarr_url"], v["radarr_key"], timeout=6).get("/api/v3/indexer"),
        "sonarr_indexers": lambda: Library(SERIES, v["sonarr_url"], v["sonarr_key"], timeout=6).get("/api/v3/indexer"),
    }
    for name, fn in tries.items():
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = None
            out[name + "_error"] = str(e)[:120]
    return out


def settings_page(request: Request, draft: dict | None = None, message: str = "", error: str = ""):
    values = config.as_dict(cfg) | (draft or {})
    status = {a: detect.check(a, values[f"{a}_url"], values[f"{a}_key"]) for a in APPS}
    status["tmdb"] = tmdb.Tmdb(cfg.tmdb_key, timeout=6).check() if cfg.tmdb_key else (False, "nincs kulcs")
    status["jellyfin"] = (jellyfin.Jellyfin(values["jellyfin_url"], cfg.jellyfin_key, timeout=6).check()
                          if values.get("jellyfin_url") and cfg.jellyfin_key else (False, "nincs kulcs"))
    opts = _options(values)
    if opts.get("indexers") is not None:
        if not draft:
            sync_trackers(opts["indexers"])
        new_ids = {i["id"] for i in _tracker_news["new"]}
        opts["indexers"].sort(key=lambda i: (i["id"] not in new_ids, i["name"].lower()))  # new trackers first
    return templates.TemplateResponse(request, "settings.html", {
        "new_ids": {i["id"] for i in _tracker_news["new"]}, "gone": _tracker_news["gone"], "in_arr": trackers.in_arr,
        "page": "settings", "s": values, "saved_keys": {a: bool(getattr(cfg, f"{a}_key")) for a in (*APPS, "tmdb", "jellyfin")},
        "draft_keys": {a: (draft or {}).get(f"{a}_key", "") for a in APPS}, "status": status,
        "opts": opts, "category_options": config.category_options, "default_cats": arr.DEFAULT_CATS, "langs": langs.LANGS, "monitor": MONITOR, "configured": cfg.configured,
        "message": message, "error": error, "short": cfg.short, "username": _account()[0] or ""})


@app.get("/settings", response_class=HTMLResponse)
def settings_view(request: Request, saved: int = 0):
    return settings_page(request, message="Elmentve." if saved else "")


@app.post("/settings", response_class=HTMLResponse)
async def settings_save(request: Request):
    form = await request.form()
    values: dict = {}
    for a in APPS:
        values[f"{a}_url"] = str(form.get(f"{a}_url", "")).strip().rstrip("/")
        key = str(form.get(f"{a}_key", "")).strip()
        if key:  # empty = keep the saved key (it is never sent back to the browser)
            values[f"{a}_key"] = key
    if str(form.get("tmdb_key", "")).strip():
        values["tmdb_key"] = str(form["tmdb_key"]).strip()
    if str(form.get("jellyfin_key", "")).strip():
        values["jellyfin_key"] = str(form["jellyfin_key"]).strip()
    if "jellyfin_url" in form:
        values["jellyfin_url"] = str(form["jellyfin_url"]).strip().rstrip("/")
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
    for name in ("radarr_profile", "radarr_root", "sonarr_profile", "sonarr_root", "sonarr_monitor",
                 "min_resolution", "language", "poll_minutes"):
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
    was_ready, old_lang, old_tmdb = cfg.configured, cfg.language, cfg.tmdb_key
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
    if cfg.configured and not was_ready:
        wake.set()  # first complete setup: fetch the trackers now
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
    """Look for the three apps; found addresses / keys fill the form, still to be saved."""
    draft, found = {}, []
    for a in APPS:
        url = detect.find_url(a)
        if url:
            draft[f"{a}_url"] = url
            found.append(a.capitalize())
        key = detect.find_key(a)
        if key and not getattr(cfg, f"{a}_key"):
            draft[f"{a}_key"] = key
    msg = (f"Megtalálva: {', '.join(found)}. Ellenőrizd, majd mentsd el." if found
           else "Egyiket sem találtam a szokásos címeken; add meg kézzel.")
    return settings_page(request, draft=draft, message=msg)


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
    with lock:
        return db.query_titles(conn, cfg.min_resolution, language=cfg.language, **kw)


def current_tracker(request: Request) -> str:
    """Selected tracker ('' = all): from ?tracker= when present, else the cookie. Unknown names count as ''."""
    value = request.query_params.get("tracker", request.cookies.get("tracker", ""))
    with lock:
        return value if value in db.trackers(conn) else ""


def new_episode_count(request: Request) -> int:
    """Episodes on the Új részek page (same tracker filter), shown next to its menu label."""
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


@app.get("/", response_class=HTMLResponse)
def discover(request: Request):
    tr = current_tracker(request)
    new_eps = [t for t in titles(kind=SERIES, statuses=IN_LIBRARY, tracker=tr) if t["new_eps"]]
    rows = [
        # eyebrow, heading, link, tracker selector?, items, text when empty (None = hide the row)
        ("a sorozataidhoz", "Új részek", "/episodes", True, new_eps[:30], None),
        ("friss a trackereken", "Filmek", "/movies", True, titles(kind=MOVIE, statuses=VISIBLE, tracker=tr, limit=30),
         "nincs megfelelő kiadás"),
        ("friss a trackereken", "Sorozatok", "/series", True, titles(kind=SERIES, statuses=VISIBLE, tracker=tr, limit=30),
         "nincs megfelelő kiadás"),
        ("radarr · sonarr", "Letöltésre vár", "/requests", False, titles(statuses=("requested",), limit=30), None),
    ]
    return page(request, "discover.html", {"rows": rows, "page": "discover", "mine": my_media(request, None)})


@app.get("/library/{kind}/{ext_id}")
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


@app.get("/title/{title_id}", response_class=HTMLResponse)
def detail(request: Request, title_id: int):
    found = titles_any_res(title_id)
    if not found:
        raise HTTPException(404)
    t = found[0]
    with lock:
        rels = db.releases_of(conn, title_id)
    for r in rels:
        r["state"] = db.release_state(t, r)
        info = nfo.parse(r["nfo"]) if r["nfo"] else {}
        r["labels"], r["rate"] = (nfo.labels(info) if info else []), nfo.video_rate(info)
    disk, sources = None, []
    if t["status"] in IN_LIBRARY:
        try:
            disk = library.details(libs[t["kind"]], t["ext_id"])
        except Exception as e:
            log.warning("library details failed for %s: %s", t["title"], e)
        sources = next((i["trackers"] for i in _collection if (i["kind"], i["ext_id"]) == (t["kind"], t["ext_id"])), [])
    arr_link = None
    if disk and disk.get("slug"):
        base, path = (cfg.radarr_url, "movie") if t["kind"] == MOVIE else (cfg.sonarr_url, "series")
        arr_link = f"{browser_url(base, request.url.hostname)}/{path}/{disk['slug']}"
    return page(request, "detail.html", {"t": t, "releases": rels, "page": t["kind"], "disk": disk,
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
    """Lazy-loaded on the detail page of a title on disk: a button that opens it in Jellyfin, or nothing."""
    if not jellyfin_client:
        return ""
    hit = _play_links.get(title_id)
    if not hit or time.time() - hit[0] > 600:
        with lock:
            t = db.get_title(conn, title_id)
        if t is None:
            raise HTTPException(404)
        item = json.loads(t["lookup_json"])
        ids = {"imdb": t["imdb"], "tmdb": item.get("tmdbId"), "tvdb": item.get("tvdbId")}
        try:
            item_id = jellyfin_client.find(t["kind"], db.display_name(t["title"], t["year"]), ids)
            link = jellyfin_client.web_link(item_id, jellyfin_client.server_id(),
                                            browser_url(cfg.jellyfin_url, request.url.hostname)) if item_id else ""
        except Exception as e:
            log.warning("Jellyfin lookup failed for %s: %s", t["title"], e)
            return ""  # not cached: tried again on the next page load
        hit = _play_links[title_id] = (time.time(), link)
    if not hit[1]:
        return ""
    return (f'<a class="btn play" href="{html.escape(hit[1])}" target="_blank" rel="noopener" title="Megnyitja a '
            f'Jellyfinben, ott a lejátszás gombbal indul"><svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z" '
            f'fill="currentColor"/></svg>Lejátszás a Jellyfinben</a>')


@app.post("/titles/{title_id}/search", response_class=HTMLResponse)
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


@app.get("/{name}", response_class=HTMLResponse)
def grid(request: Request, name: str):
    if name not in PAGES:
        raise HTTPException(404)
    heading, kind, statuses, filterable, only_new = PAGES[name]
    tr = current_tracker(request) if filterable else ""
    items = titles(kind=kind, statuses=statuses, tracker=tr)
    if only_new:
        items = [t for t in items if t["new_eps"]]
    # "összes →" on Felfedezés opens the full list only; the sidebar entry shows Saját média above it
    full_list = bool(request.query_params.get("osszes"))
    mine = my_media(request, kind) if name in ("movies", "series") and not full_list else None
    return page(request, "grid.html", {"heading": heading, "filterable": filterable, "page": name,
                                       "titles": items, "mine": mine})


def _render(request: Request, title_id: int, view: str, error: str = ""):
    t = titles_any_res(title_id)
    if not t:
        raise HTTPException(404)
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


@app.post("/titles/{title_id}/episodes", response_class=HTMLResponse)
def grab_new_episodes(request: Request, title_id: int):
    """Card button on series with new episodes: grab what covers them (selected tracker, or any)."""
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
def grab_release(title_id: int, guid: str = Form(...)):
    """Letöltés gomb on the detail page: exactly this release."""
    with lock:
        t = db.get_title(conn, title_id)
        rel = db.release(conn, guid)
    if t is None or rel is None or rel["title_id"] != title_id:
        raise HTTPException(404)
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


@app.get("/titles/{title_id}/seasons", response_class=HTMLResponse)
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


@app.post("/titles/{title_id}/seasons/grab", response_class=HTMLResponse)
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
