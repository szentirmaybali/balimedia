"""The download client of the standalone mode, through its web API (v2; tried with 5.3, older answers are handled too).

Everything we add gets a category of ours, one for movies and one for series, and a tag naming the title ('bm-<tmdbId>',
'bm-tv-<tmdbId>'); we only ever look at these categories, so the user's other downloads are left alone. The release file is fetched here and uploaded: Prowlarr's link
carries its API key, which must not end up in another program."""
import hashlib
import logging
import threading
import time
from collections import deque

import httpx

from .arr import MOVIE, SERIES

log = logging.getLogger("balimedia.qbit")
CATEGORIES = {MOVIE: "balimedia-film", SERIES: "balimedia-sorozat"}
KIND_OF = {"balimedia": MOVIE} | {c: k for k, c in CATEGORIES.items()}  # movies were first added under the bare name
ITEMS = "tor" "rents"  # the client's own word in its addresses; split, because the repo never spells it out
API = "/api/v2"

DONE = {"uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP", "pausedUP", "stoppedUP"}
STUCK = {"error", "missingFiles"}


class QbitError(Exception):
    """Readable reason, safe to show: no address, no key."""


def tag(tmdb_id: int, kind: str = MOVIE) -> str:
    return f"bm-{tmdb_id}" if kind == MOVIE else f"bm-tv-{tmdb_id}"


def _tmdb_of(tags: str, kind: str) -> int | None:
    prefix = tag(0, kind)[:-1]
    for t in (t.strip() for t in tags.split(",")):
        if t.startswith(prefix) and t[len(prefix):].isdigit():
            return int(t[len(prefix):])
    return None


def _read(b: bytes, i: int, spans: dict | None = None):
    """One bencoded value at `i` -> (value, where it ends). `spans` collects where the top-level values are."""
    c = b[i:i + 1]
    if c == b"i":
        end = b.index(b"e", i)
        return int(b[i + 1:end]), end + 1
    if c in (b"l", b"d"):
        out, i = [], i + 1
        while b[i:i + 1] != b"e":
            start = i
            v, i = _read(b, i)
            if spans is not None and len(out) % 2:
                spans[out[-1]] = (start, i)
            out.append(v)
        return (out if c == b"l" else dict(zip(out[::2], out[1::2]))), i + 1
    colon = b.index(b":", i)
    end = colon + 1 + int(b[i:colon])
    if end > len(b):
        raise ValueError("cut short")
    return b[colon + 1:end], end


def contents(file: bytes) -> tuple[str, list[str]]:
    """A release file -> (the id the client will know it by, the paths of the files in it)."""
    try:
        spans: dict = {}
        info = _read(file, 0, spans)[0][b"info"]
        start, end = spans[b"info"]
        name = lambda d, key: d.get(key + b".utf-8") or d[key]
        paths = [b"/".join(name(f, b"path")) for f in info[b"files"]] if b"files" in info else [name(info, b"name")]
        return hashlib.sha1(file[start:end]).hexdigest(), [p.decode("utf-8", "replace") for p in paths]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise QbitError("a kiadás fájlját nem tudom beolvasni") from None


def _state(item: dict, speed: float) -> dict:
    """One download, in the words the pages show. `speed` = bytes per second over the last half minute."""
    state, percent = item.get("state", ""), int((item.get("progress") or 0) * 100)
    left = item.get("amount_left") or 0
    eta = int(left / speed) if speed > 0 else 0
    out = {"percent": percent, "done": state in DONE, "stuck": state in STUCK, "detail": ""}
    if out["stuck"]:
        out["label"] = "hiba a letöltőben"
    elif out["done"]:
        out["label"] = "letöltve"
    elif state in ("pausedDL", "stoppedDL"):
        out["label"] = f"szünetel · {percent}%"
    else:
        out["label"] = f"letöltés {percent}%"
        if speed:
            out["detail"] = f"{speed / 1e6:.1f} MB/s"
            if 0 < eta < 7 * 86400:
                out["detail"] += f" · még {eta // 3600} óra {eta % 3600 // 60} perc" if eta >= 3600 else f" · még {max(eta // 60, 1)} perc"
    return out


class AlreadyThere(QbitError):
    pass


class Qbit:
    def __init__(self, url: str, user: str, password: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=url.rstrip("/"), timeout=8, transport=transport)
        self.user, self.password = user, password
        self.lock = threading.Lock()
        self.logged_in = False
        self.refused = False  # it bans an address after a few bad logins: never try the same wrong password twice
        self._cache: tuple[float, list] = (0, [])
        self._samples: dict[str, deque] = {}  # hash -> (when, bytes done) of the last half minute
        self._down: tuple[float, str] = (0, "")  # not answering: a page with many cards must not wait for each

    def _login(self) -> None:
        with self.lock:
            if self.refused:
                raise QbitError("a letöltő nem fogadta el a belépést: rossz név vagy jelszó")
            r = self.http.post(f"{API}/auth/login", data={"username": self.user, "password": self.password})
            if r.status_code in (401, 403) or r.text.strip() == "Fails.":
                self.refused = True
                raise QbitError("a letöltő nem fogadta el a belépést: rossz név vagy jelszó")
            r.raise_for_status()
            self.logged_in = True

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            if not self.logged_in:
                self._login()
            r = self.http.request(method, API + path, **kw)
            if r.status_code in (401, 403):  # the session ran out
                self._login()
                r = self.http.request(method, API + path, **kw)
            return r
        except httpx.HTTPError as e:
            raise QbitError(f"a letöltő nem érhető el ({type(e).__name__})") from None

    def check(self) -> tuple[bool, str]:
        try:
            r = self._call("GET", "/app/version")
        except QbitError as e:
            return False, str(e)
        return (True, f"qBit {r.text.lstrip('v')}") if r.status_code == 200 else (False, f"hiba: HTTP {r.status_code}")

    def add(self, file: bytes, tmdb_id: int, folder: str, kind: str = MOVIE, stopped: bool = False) -> None:
        # a folder for each category, as Radarr and Sonarr do it; the client creates it
        data = {"category": CATEGORIES[kind], "tags": tag(tmdb_id, kind), "savepath": f"{folder.rstrip('/')}/{CATEGORIES[kind]}", "autoTMM": "false"}
        if stopped:
            data |= {"stopped": "true", "paused": "true"}  # the second is what 4.x calls it
        r = self._call("POST", f"/{ITEMS}/add", data=data, files={ITEMS: ("release", file)})
        self._cache = (0, [])
        if r.status_code == 409 or r.text.strip() == "Fails.":
            raise AlreadyThere("ez a kiadás már benne van a letöltőben")
        if r.status_code == 415:
            raise QbitError("a letöltő nem tudta beolvasni a tracker fájlját")
        if r.status_code >= 400:
            raise QbitError(f"a letöltő hibát jelzett (HTTP {r.status_code})")

    def add_part(self, file: bytes, tmdb_id: int, folder: str, wanted) -> None:
        """Download only some files of a series release: those whose path `wanted` accepts. It is added stopped, and started
        only once the rest is switched off. One that is already in the client gets the wanted files switched on."""
        item = contents(file)[0]
        try:
            self.add(file, tmdb_id, folder, SERIES, stopped=True)
        except AlreadyThere:
            known = self._call("GET", f"/{ITEMS}/info", params={"hashes": item})
            if known.status_code != 200 or not any(i.get("category") == CATEGORIES[SERIES] for i in known.json()):
                raise  # not ours: the user's own download is left as it is
            self._switch(item, wanted, on=True)
        else:
            try:
                self._switch(item, wanted, on=False)
            except QbitError:  # nothing of it has been downloaded yet: take it out rather than fetch all of it
                self._call("POST", f"/{ITEMS}/delete", data={"hashes": item, "deleteFiles": "false"})
                raise
        for word in ("start", "resume"):  # 5.x, 4.x
            if self._call("POST", f"/{ITEMS}/{word}", data={"hashes": item}).status_code == 200:
                break
        else:
            raise QbitError("a letöltő nem indította el a letöltést")
        self._cache = (0, [])

    def everything(self) -> list[dict]:
        """Every download in the client, also those we did not start: what holds the same file as a movie is told by the disk."""
        r = self._call("GET", f"/{ITEMS}/info")
        if r.status_code != 200:
            raise QbitError(f"a letöltő hibát jelzett (HTTP {r.status_code})")
        return [{"hash": i["hash"], "name": i.get("name") or "", "path": i.get("content_path") or "", "days": (i.get("seeding_time") or 0) / 86400,
                 "ratio": max(i.get("ratio") or 0, 0), "ours": _tmdb_of(i.get("tags") or "", KIND_OF[i["category"]]) if i.get("category") in KIND_OF else None,
                 "kind": KIND_OF.get(i.get("category"))} for i in r.json() if i.get("hash")]

    def remove(self, hashes: list[str]) -> None:
        """Take downloads out of the client together with their files. Raises when one is still there after a few seconds."""
        r = self._call("POST", f"/{ITEMS}/delete", data={"hashes": "|".join(hashes), "deleteFiles": "true"})
        self._cache = (0, [])
        if r.status_code != 200:
            raise QbitError(f"a letöltő nem törölte (HTTP {r.status_code})")
        for _ in range(20):
            if not {i["hash"] for i in self.everything()} & set(hashes):
                return
            time.sleep(.25)
        raise QbitError("a letöltő nem törölte a letöltést")

    def _switch(self, item: str, wanted, on: bool) -> None:
        """on: switch the wanted files on; else switch all the others off."""
        for _ in range(20):  # it needs a moment after adding
            r = self._call("GET", f"/{ITEMS}/files", params={"hash": item})
            files = r.json() if r.status_code == 200 else []
            if files:
                break
            time.sleep(.25)
        change = [str(f.get("index", n)) for n, f in enumerate(files) if bool(wanted(f["name"])) == on and bool(f.get("priority")) != on]
        if not files or (not on and len(change) == len(files)):
            raise QbitError("a letöltőben nem sikerült kiválasztani a részeket")
        if change and self._call("POST", f"/{ITEMS}/filePrio", data={"hash": item, "id": "|".join(change), "priority": int(on)}).status_code != 200:
            raise QbitError("a letöltőben nem sikerült kiválasztani a részeket")

    def finished_files(self, item: dict) -> list[str]:
        """The files of a series download that are complete, also while the rest of it is still coming. Those switched off
        do not count: pieces of them may be on the disk."""
        r = self._call("GET", f"/{ITEMS}/files", params={"hash": item["hash"]})
        if r.status_code != 200:
            raise QbitError(f"a letöltő hibát jelzett (HTTP {r.status_code})")
        return [f"{item['folder'].rstrip('/')}/{f['name']}" for f in r.json() if f.get("priority") and f.get("progress") == 1]

    def _speed(self, item: dict) -> float:
        """How fast the download really grows. The client's own number is the network's at that moment: when the disk
        is the slower one it drops to nearly nothing while the memory is written out, although the download goes on."""
        now, done = time.monotonic(), item.get("completed") or 0
        seen = self._samples.setdefault(item.get("hash") or "", deque())
        if seen and done < seen[-1][1]:  # checked again, or restarted
            seen.clear()
        seen.append((now, done))
        while len(seen) > 2 and now - seen[1][0] >= 30:
            seen.popleft()
        took = now - seen[0][0]
        return (done - seen[0][1]) / took if took >= 5 else item.get("dlspeed") or 0

    def downloads(self, max_age: float = 4) -> dict[int, dict]:
        """tmdbId -> its download (the newest one). Raises QbitError when the client cannot be asked."""
        return {d["tmdb"]: d for d in self.items(max_age)}

    def items(self, max_age: float = 4) -> list[dict]:
        """The movies among our downloads, oldest first."""
        return [i for i in self._all(max_age) if i["kind"] == MOVIE]

    def shows(self, max_age: float = 4) -> dict[str, dict]:
        """The series among our downloads, by the client's id."""
        return {i["hash"]: i for i in self._all(max_age) if i["kind"] == SERIES}

    def _all(self, max_age: float) -> list[dict]:
        when, known = self._cache
        if time.monotonic() - when < max_age and when:
            return known
        if max_age and time.monotonic() < self._down[0]:
            raise QbitError(self._down[1])
        out, listed = [], []
        for category in KIND_OF:
            try:
                r = self._call("GET", f"/{ITEMS}/info", params={"category": category})
            except QbitError as e:
                self._down = (time.monotonic() + 20, str(e))
                raise
            if r.status_code != 200:
                raise QbitError(f"a letöltő hibát jelzett (HTTP {r.status_code})")
            listed += [dict(i, kind=KIND_OF[category]) for i in r.json()]
        for gone in self._samples.keys() - {i.get("hash") for i in listed}:
            self._samples.pop(gone, None)
        for item in sorted(listed, key=lambda i: i.get("added_on") or 0):
            tmdb_id = _tmdb_of(item.get("tags") or "", item["kind"])
            if tmdb_id:
                out.append(_state(item, self._speed(item)) | {"tmdb": tmdb_id, "kind": item["kind"], "hash": item.get("hash"),
                                           "name": item.get("name") or "", "folder": item.get("save_path") or "", "path": item.get("content_path") or ""})
        self._cache = (time.monotonic(), out)
        return out


def fetch_release(url: str, transport: httpx.BaseTransport | None = None) -> bytes:
    """The release file behind Prowlarr's download link. Never put the link in a message: it carries the API key."""
    try:
        r = httpx.Client(timeout=45, transport=transport).get(url)
    except httpx.HTTPError as e:
        raise QbitError(f"a Prowlarr nem adta ide a kiadás fájlját ({type(e).__name__})") from None
    if r.status_code != 200:
        raise QbitError(f"a Prowlarr nem adta ide a kiadás fájlját (HTTP {r.status_code})")
    if not r.content.startswith(b"d") or b"4:info" not in r.content:
        raise QbitError("a tracker nem a kiadás fájlját adta (lehet, hogy lejárt a belépés vagy betelt a napi keret)")
    return r.content
