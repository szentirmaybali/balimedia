"""TMDB (api.themoviedb.org/3): overviews in the chosen language (Radarr/Sonarr hand out English text only), and
whether a series goes on (fill_status). TMDB answers an empty overview when the title has no translation in that
language; we keep that as '' (= none, show the English one) so it is not asked again until the language changes."""
import json
import logging
import time

import httpx

from .arr import MOVIE

log = logging.getLogger("balimedia.tmdb")
API = "https://api.themoviedb.org/3"


def why(e: httpx.HTTPError) -> str:
    """Error text without the URL: with a v3 key the URL carries the key."""
    if isinstance(e, httpx.HTTPStatusError):
        return "hibás kulcs" if e.response.status_code == 401 else f"HTTP {e.response.status_code}"
    return type(e).__name__


class Tmdb:
    def __init__(self, key: str, transport: httpx.BaseTransport | None = None, timeout: float = 15):
        # a v4 "API Read Access Token" is a long JWT sent as Bearer; the v3 "API key" is a query parameter
        bearer = key.startswith("eyJ")
        self.http = httpx.Client(base_url=API, timeout=timeout, transport=transport,
                                 headers={"Authorization": f"Bearer {key}"} if bearer else {},
                                 params={} if bearer else {"api_key": key})

    def get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params)
        if r.status_code == 404 and path != "/configuration":
            return {}  # TMDB does not know this id: no overview, not an outage
        r.raise_for_status()
        return r.json()

    def overview(self, kind: str, ext_id: int, language: str, imdb: str | None = None) -> str:
        """Overview in `language`, '' when TMDB has none. Movies are keyed by tmdbId, series by tvdbId,
        then by IMDb id: TMDB lacks the TVDB link on some series."""
        if kind == MOVIE:
            return self.get(f"/movie/{ext_id}", language=language).get("overview") or ""
        if ext_id < 0:  # keyed by its TMDB id (shows.py)
            return self.get(f"/tv/{-ext_id}", language=language).get("overview") or ""
        found = self.get(f"/find/{ext_id}", external_source="tvdb_id", language=language).get("tv_results")
        if not found and imdb:
            found = self.get(f"/find/{imdb}", external_source="imdb_id", language=language).get("tv_results")
        return (found[0].get("overview") or "") if found else ""

    def series_status(self, tmdb_id: int) -> dict:
        """{"status", "next", "last"} of a series: TMDB's status text, the next episode's and the last air date."""
        d = self.get(f"/tv/{tmdb_id}")
        return {"status": d.get("status") or "", "next": (d.get("next_episode_to_air") or {}).get("air_date"),
                "last": d.get("last_air_date")}

    def check(self) -> tuple[bool, str]:
        try:
            self.get("/configuration")
            return True, "elérhető"
        except httpx.HTTPError as e:
            return False, why(e)


def fill(conn, lock, client: Tmdb, language: str) -> int:
    """Fetch the overview in `language` for every title that lacks it. Network calls run outside the lock.
    Stops at the first failure (bad key, TMDB down): the rest is tried on the next poll."""
    with lock:
        todo = conn.execute("SELECT id, kind, ext_id, imdb FROM titles WHERE overview_tr_lang IS NOT ?",
                            (language,)).fetchall()
    done = 0
    for tid, kind, ext_id, imdb in todo:
        try:
            text = client.overview(kind, ext_id, language, imdb)
        except httpx.HTTPError as e:
            log.warning("tmdb overview failed (%s %s): %s", kind, ext_id, why(e))
            break
        with lock:
            conn.execute("UPDATE titles SET overview_tr = ?, overview_tr_lang = ? WHERE id = ?",
                         (text, language, tid))
            conn.commit()
        done += 1
    if done:
        log.info("tmdb: %d overview(s) in '%s'", done, language)
    return done


STATUS_AGE = {"running": 7 * 86400, "closed": 30 * 86400}  # ask again: weekly while it runs, monthly once it ended
STATUS_BATCH = 40  # per poll, so the first round over a big library is spread out


def fill_status(conn, lock, client: Tmdb, now: float | None = None) -> int:
    """Ask TMDB whether each series goes on (its tmdbId is in the Sonarr lookup object). Network calls run
    outside the lock; stops at the first failure, the rest is tried on the next poll."""
    now = time.time() if now is None else now
    with lock:
        rows = conn.execute("SELECT id, lookup_json, tv_status, tv_checked FROM titles WHERE kind = 'series' "
                            "ORDER BY tv_checked IS NOT NULL, tv_checked").fetchall()
    todo = []
    for tid, lookup, status, checked in rows:
        age = STATUS_AGE["closed" if status in ("Ended", "Canceled") else "running"]
        tmdb_id = json.loads(lookup).get("tmdbId")
        if tmdb_id and (checked is None or now - checked >= age):
            todo.append((tid, tmdb_id))
    done = 0
    for tid, tmdb_id in todo[:STATUS_BATCH]:
        try:
            info = client.series_status(tmdb_id)
        except httpx.HTTPError as e:
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                info = {"status": None, "next": None, "last": None}  # unknown to TMDB: Sonarr's shows, asked again in a week
            else:
                log.warning("tmdb status failed (%s): %s", tmdb_id, why(e))
                break
        with lock:
            conn.execute("UPDATE titles SET tv_status = ?, tv_next = ?, tv_last = ?, tv_checked = ? WHERE id = ?",
                         (info["status"] or None, info["next"], info["last"], now, tid))
            conn.commit()
        done += 1
    if done:
        log.info("tmdb: %d series status(es)", done)
    return done
