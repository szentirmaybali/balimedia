"""Translated overviews from TMDB (api.themoviedb.org/3). Radarr/Sonarr hand out English text only.
TMDB answers an empty overview when the title has no translation in that language; we keep that as ''
(= none, show the English one) so it is not asked again until the language changes."""
import logging

import httpx

from .arr import MOVIE

log = logging.getLogger("balimedia.tmdb")
API = "https://api.themoviedb.org/3"


def _why(e: httpx.HTTPError) -> str:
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

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(path, params=params)
        if r.status_code == 404 and path != "/configuration":
            return {}  # TMDB does not know this id: no overview, not an outage
        r.raise_for_status()
        return r.json()

    def overview(self, kind: str, ext_id: int, language: str, imdb: str | None = None) -> str:
        """Overview in `language`, '' when TMDB has none. Movies are keyed by tmdbId, series by tvdbId,
        then by IMDb id: TMDB lacks the TVDB link on some series."""
        if kind == MOVIE:
            return self._get(f"/movie/{ext_id}", language=language).get("overview") or ""
        found = self._get(f"/find/{ext_id}", external_source="tvdb_id", language=language).get("tv_results")
        if not found and imdb:
            found = self._get(f"/find/{imdb}", external_source="imdb_id", language=language).get("tv_results")
        return (found[0].get("overview") or "") if found else ""

    def check(self) -> tuple[bool, str]:
        try:
            self._get("/configuration")
            return True, "elérhető"
        except httpx.HTTPError as e:
            return False, _why(e)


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
            log.warning("tmdb overview failed (%s %s): %s", kind, ext_id, _why(e))
            break
        with lock:
            conn.execute("UPDATE titles SET overview_tr = ?, overview_tr_lang = ? WHERE id = ?",
                         (text, language, tid))
            conn.commit()
        done += 1
    if done:
        log.info("tmdb: %d overview(s) in '%s'", done, language)
    return done
