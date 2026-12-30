"""Find Prowlarr without being told where it is.
Address: try the usual hosts on its default port; /ping answers without a key, and the start page's <title> tells
whether it is Prowlarr. API key: only readable when its config folder is mounted (read-only) under one of CONFIG_DIRS,
as <dir>/prowlarr/config.xml; otherwise the user pastes it."""
import os
import re

import httpx

PORT = 9696
HOSTS = ("host.docker.internal", "localhost", "172.17.0.1", "prowlarr")
CONFIG_DIRS = ("/arr-config",)
_KEY = re.compile(r"<ApiKey>([0-9a-fA-F]{20,64})</ApiKey>")


def find_url(client: httpx.Client | None = None) -> str | None:
    client = client or httpx.Client(timeout=1.5)
    for host in HOSTS:
        url = f"http://{host}:{PORT}"
        try:
            if client.get(f"{url}/ping").status_code != 200:
                continue
            start = client.get(f"{url}/", follow_redirects=True).text.lower()  # to the login page, when it asks for one
            if "<title>prowlarr</title>" in start or "<title>login - prowlarr</title>" in start:
                return url
        except httpx.HTTPError:
            continue
    return None


def find_key(dirs=CONFIG_DIRS) -> str | None:
    for d in dirs:
        path = os.path.join(d, "prowlarr", "config.xml")
        try:
            with open(path, encoding="utf-8") as f:
                m = _KEY.search(f.read())
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def check(url: str, key: str, client: httpx.Client | None = None) -> tuple[bool, str]:
    """Does this address + key reach Prowlarr? (ok, message for the page)"""
    if not url:
        return False, "nincs cím"
    if not key:
        return False, "nincs API-kulcs"
    client = client or httpx.Client(timeout=5)
    try:
        r = client.get(f"{url.rstrip('/')}/api/v1/system/status", headers={"X-Api-Key": key})
    except httpx.HTTPError as e:
        return False, f"nem elérhető ({type(e).__name__})"
    if r.status_code == 401:
        return False, "rossz API-kulcs"
    if r.status_code != 200:
        return False, f"hiba: HTTP {r.status_code}"
    info = r.json()
    name = info.get("appName", "")
    if name != "Prowlarr":
        return False, f"ez nem Prowlarr, hanem {name or 'ismeretlen'}"
    return True, f"{name} {info.get('version', '')}"
