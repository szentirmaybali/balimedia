"""Find Prowlarr / Radarr / Sonarr without being told where they are.
Address: try the usual hosts on each app's default port; /ping answers without a key, and the start
page's <title> tells which app it is. API key: only readable when the apps' config folders are mounted
(read-only) under one of CONFIG_DIRS, as <dir>/<app>/config.xml; otherwise the user pastes it."""
import os
import re

import httpx

PORTS = {"prowlarr": 9696, "radarr": 7878, "sonarr": 8989}
API = {"prowlarr": "v1", "radarr": "v3", "sonarr": "v3"}
HOSTS = ("host.docker.internal", "localhost", "172.17.0.1", "{app}")
CONFIG_DIRS = ("/arr-config",)
_KEY = re.compile(r"<ApiKey>([0-9a-fA-F]{20,64})</ApiKey>")


def find_url(app: str, client: httpx.Client | None = None) -> str | None:
    client = client or httpx.Client(timeout=1.5)
    for host in HOSTS:
        url = f"http://{host.format(app=app)}:{PORTS[app]}"
        try:
            if client.get(f"{url}/ping").status_code != 200:
                continue
            start = client.get(f"{url}/", follow_redirects=True).text.lower()  # to the login page, when it asks for one
            if f"<title>{app}</title>" in start or f"<title>login - {app}</title>" in start:
                return url
        except httpx.HTTPError:
            continue
    return None


def find_key(app: str, dirs=CONFIG_DIRS) -> str | None:
    for d in dirs:
        path = os.path.join(d, app, "config.xml")
        try:
            with open(path, encoding="utf-8") as f:
                m = _KEY.search(f.read())
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def check(app: str, url: str, key: str, client: httpx.Client | None = None) -> tuple[bool, str]:
    """Does this address + key reach the expected app? (ok, message for the page)"""
    if not url:
        return False, "nincs cím"
    if not key:
        return False, "nincs API-kulcs"
    client = client or httpx.Client(timeout=5)
    try:
        r = client.get(f"{url.rstrip('/')}/api/{API[app]}/system/status", headers={"X-Api-Key": key})
    except httpx.HTTPError as e:
        return False, f"nem elérhető ({type(e).__name__})"
    if r.status_code == 401:
        return False, "rossz API-kulcs"
    if r.status_code != 200:
        return False, f"hiba: HTTP {r.status_code}"
    info = r.json()
    name = info.get("appName", "")
    if name.lower() != app:
        return False, f"ez nem {app.capitalize()}, hanem {name or 'ismeretlen'}"
    return True, f"{name} {info.get('version', '')}"
