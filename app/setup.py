"""What telepito.sh runs inside the balimedia container on an empty machine: gives the freshly installed apps one common
account, makes them known to balimedia, and tries the result.   python -m app.setup apps|trackers|folders
The answers come on stdin as `name=value` lines, so no password shows up in a process list or a file. Prints
`ok|bad|warn<TAB>text` lines, never a key or a password. Can be run again: what is already set up is left as it is."""
import json
import os
import sqlite3
import sys
import time

import httpx

from . import auth, config, detect, importer, jellyfin, qbit, tmdb
from .arr import Prowlarr

WAIT_S = 180  # a first start on a slow machine
LIBRARIES = (("Filmek", "movies", "movie_folder"), ("Sorozatok", "tvshows", "show_folder"))
CLIENT = 'MediaBrowser Client="balimedia", Device="telepito", DeviceId="balimedia-telepito", Version="1"'


class SetupError(Exception):
    """Readable reason, safe to show."""


def say(state: str, text: str) -> None:
    print(f"{state}\t{text}", flush=True)


def until(ready, wait: float = WAIT_S, pause: float = 2):
    """The first true answer of ready(), or None when the time is up. An app that is still starting is no error."""
    end = time.monotonic() + wait
    while True:
        try:
            if answer := ready():
                return answer
        except (httpx.HTTPError, OSError, ValueError):
            pass
        if time.monotonic() > end:
            return None
        time.sleep(pause)


def http(url: str, transport=None) -> httpx.Client:
    return httpx.Client(base_url=url.rstrip("/"), timeout=30, transport=transport)


def set_up_prowlarr(url: str, user: str, password: str, transport=None, wait: float = WAIT_S) -> str:
    """-> its API key. Without a login Prowlarr lets nobody in, so it gets the common account."""
    key = until(lambda: detect.find_key("prowlarr"), wait)
    if not key:
        raise SetupError("nem készült el a beállításfájlja")
    c = http(url, transport)
    c.headers["X-Api-Key"] = key
    host = until(lambda: (r := c.get("/api/v1/config/host")).status_code == 200 and r.json(), wait)
    if not host:
        raise SetupError("nem válaszol")
    if host.get("authenticationMethod") in (None, "none"):
        r = c.put(f"/api/v1/config/host/{host['id']}", json=host | {"authenticationMethod": "forms", "authenticationRequired": "enabled",
                                                                    "username": user, "password": password, "passwordConfirmation": password})
        if r.status_code not in (200, 202):
            raise SetupError(f"a belépést nem sikerült beállítani (HTTP {r.status_code})")
    return key


def set_up_qbit(url: str, user: str, password: str, first: str, folder: str, transport=None, wait: float = WAIT_S) -> None:
    """Change the password of the first start to the common one. first = the temporary one from its log."""
    def login(name: str, word: str):
        c = http(url, transport)
        r = c.post(f"{qbit.API}/auth/login", data={"username": name, "password": word}, headers={"Referer": url})
        return c if r.status_code in (200, 204) and "Fails" not in r.text else None
    if not until(lambda: http(url, transport).get("/").status_code < 500, wait):
        raise SetupError("nem válaszol")
    if login(user, password):  # set up earlier
        return
    c = first and login("admin", first)
    if not c:
        raise SetupError("nem enged be sem a közös fiókkal, sem az első indításkor kapott jelszóval")
    r = c.post(f"{qbit.API}/app/setPreferences", data={"json": json.dumps(
        {"save_path": folder, "locale": "hu", "web_ui_username": user, "web_ui_password": password})})
    if r.status_code != 200 or not login(user, password):
        raise SetupError("a jelszót nem sikerült beállítani")


def set_up_jellyfin(url: str, user: str, password: str, folders: dict, language: str, transport=None, wait: float = WAIT_S) -> str:
    """Its first-start wizard: account, the two libraries. -> an API key for balimedia."""
    c = http(url, transport)
    info = until(lambda: (r := c.get("/System/Info/Public")).status_code == 200 and r.json(), wait)
    if not info:
        raise SetupError("nem válaszol")

    def ask(method: str, path: str, **kw):
        r = c.request(method, path, **kw)
        if r.status_code >= 400:
            raise SetupError(f"egy lépést nem fogadott el (HTTP {r.status_code})")
        return r
    if not info.get("StartupWizardCompleted"):
        lang = language or "en"
        ask("POST", "/Startup/Configuration", json={"UICulture": lang, "MetadataCountryCode": {"en": "US", "cs": "CZ"}.get(lang, lang.upper()),
                                                    "PreferredMetadataLanguage": lang})
        until(lambda: c.get("/Startup/User").status_code == 200, min(wait, 60))  # this makes the first account
        ask("POST", "/Startup/User", json={"Name": user, "Password": password})
        ask("POST", "/Startup/RemoteAccess", json={"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False})
        ask("POST", "/Startup/Complete")
    r = c.post("/Users/AuthenticateByName", json={"Username": user, "Pw": password}, headers={"Authorization": CLIENT})
    if r.status_code != 200:
        raise SetupError("már be volt állítva, más fiókkal")
    c.headers["Authorization"] = f'{CLIENT}, Token="{r.json()["AccessToken"]}"'
    there = {p for lib in ask("GET", "/Library/VirtualFolders").json() for p in lib.get("Locations") or []}
    for name, kind, field in LIBRARIES:
        if folders[field] not in there:
            ask("POST", "/Library/VirtualFolders", params={"name": name, "collectionType": kind, "paths": folders[field], "refreshLibrary": "true"},
                json={"LibraryOptions": {}})
    keys = lambda: [k["AccessToken"] for k in ask("GET", "/Auth/Keys").json()["Items"] if k.get("AppName") == "balimedia"]
    if not keys():
        ask("POST", "/Auth/Keys", params={"app": "balimedia"})
    return keys()[-1]


def apps(conn, answers: dict) -> None:
    """Every app gets the account, balimedia their addresses and keys. One that fails does not hold up the others."""
    cfg, user, password = config.load(conn), answers["user"], answers["password"]
    new: dict = {}

    def step(name: str, done: str, work) -> None:
        try:
            new.update(work() or {})
            say("ok", f"{name}: {done}")
        except SetupError as e:
            say("bad", f"{name}: {e}")
        except (httpx.HTTPError, KeyError, ValueError) as e:
            say("bad", f"{name}: váratlan válasz ({type(e).__name__})")
    step("Prowlarr", "belépés beállítva, a kulcsát megkapta a balimedia",
         lambda: {"prowlarr_key": set_up_prowlarr(cfg.prowlarr_url, user, password)})
    step("qBittorrent", "jelszó és letöltési mappa beállítva",
         lambda: set_up_qbit(cfg.qbit_url, user, password, answers.get("qbit_first", ""), cfg.qbit_folder) or {"qbit_user": user, "qbit_password": password})
    if answers.get("jellyfin"):
        step("Jellyfin", "fiók, Filmek és Sorozatok könyvtár kész",
             lambda: {"jellyfin_key": set_up_jellyfin(cfg.jellyfin_url, user, password, config.as_dict(cfg), cfg.language)})
    if answers.get("tmdb"):
        good, text = tmdb.Tmdb(answers["tmdb"], timeout=10).check()
        say("ok" if good else "bad", f"TMDB: {text}")
        new |= {"tmdb_key": answers["tmdb"]} if good else {}
    elif not cfg.tmdb_key:
        say("warn", "TMDB: nincs kulcs, a Beállításokban pótolhatod. Addig a balimedia nem mutat kiadásokat")
    config.save(conn, new)
    if config.get_raw(conn, "password_hash"):
        say("ok", "balimedia: a fiókja már megvolt")
    else:
        config.set_raw(conn, "username", user)
        config.set_raw(conn, "password_hash", auth.hash_password(password))
        say("ok", "balimedia: fiók kész")


def trackers(conn, transport=None) -> None:
    """Watch every tracker the user has added to Prowlarr, and ask each one once. Downloads nothing."""
    cfg = config.load(conn)
    p = Prowlarr(cfg.prowlarr_url, cfg.prowlarr_key, transport)
    try:
        found = [i for i in p.indexers() if i.get("enable", True)]
    except httpx.HTTPError as e:
        return say("bad", f"a Prowlarr nem adta meg a trackereket ({type(e).__name__})")
    if not found:
        return say("none", "a Prowlarrban még nincs tracker")
    for i in found:
        try:
            say("ok", f"{i['name']}: {len(p.latest(i['id']))} friss kiadás")
        except httpx.HTTPError as e:
            say("warn", f"{i['name']}: most nem válaszolt ({type(e).__name__}), a balimedia később újra megkérdezi")
    config.save(conn, {"indexer_ids": [i["id"] for i in found]})
    config.set_raw(conn, "known_indexers", {str(i["id"]): i["name"] for i in found})


def folders(conn) -> None:
    """Try with a small file of our own what will happen to a finished download."""
    cfg = config.load(conn)
    good, text = importer.check(cfg.qbit_folder, cfg.movie_folder, cfg.show_folder)
    if not good:
        return say("bad", f"Mappák: {text}")
    name = f".balimedia-proba-{os.getpid()}"
    made = []
    try:
        first = os.path.join(cfg.qbit_folder, name)
        with open(first, "x") as f:
            made.append(first)
            f.write("proba")
        for folder in (cfg.movie_folder, cfg.show_folder):
            os.link(first, os.path.join(folder, name))
            made.append(os.path.join(folder, name))
        say("ok", "Mappák: a mappába rakás kipróbálva, nem foglal dupla helyet")
    except OSError as e:
        say("bad", f"Mappák: ezen a lemezen nem működik a mappába rakás ({e.strerror})")
    finally:
        for path in made:
            os.unlink(path)


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what not in ("apps", "trackers", "folders"):
        sys.exit("python -m app.setup apps|trackers|folders")
    answers = dict(line.rstrip("\n").split("=", 1) for line in sys.stdin if "=" in line) if what == "apps" else {}
    # balimedia itself makes the database at its first start and holds it meanwhile, which takes long on a slow disk
    if not until(lambda: httpx.get("http://127.0.0.1:8095/login", timeout=5).status_code == 200):
        return say("bad", "a balimedia nem indult el, a hiba oka: docker logs balimedia")
    conn = sqlite3.connect(config.db_path(), timeout=60)
    conn.row_factory = sqlite3.Row
    {"apps": lambda: apps(conn, answers), "trackers": lambda: trackers(conn), "folders": lambda: folders(conn)}[what]()


if __name__ == "__main__":
    main()
