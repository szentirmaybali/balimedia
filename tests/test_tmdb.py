import threading

import httpx

from app import db, tmdb
from app.arr import MOVIE, SERIES

ROUTES = {
    "/3/movie/603": {"overview": "Neo egy hacker..."},
    "/3/movie/1": {"overview": ""},  # no Hungarian translation
    "/3/find/81189": {"tv_results": [{"overview": "Walter White kémiatanár..."}]},
    "/3/find/77": {"tv_results": []},  # TMDB lacks the TVDB link
    "/3/find/tt0000077": {"tv_results": [{"overview": "IMDb alapján"}]},
}


def client(seen, status=200):
    def handler(req):
        seen.append(req)
        if status != 200:
            return httpx.Response(status)
        path = req.url.path
        return httpx.Response(200, json=ROUTES[path]) if path in ROUTES else httpx.Response(404)
    return handler


def add(conn, kind, ext_id, overview="English text"):
    key = "tmdbId" if kind == MOVIE else "tvdbId"
    return db.upsert_title(conn, kind, {key: ext_id, "title": f"T{ext_id}", "overview": overview}, in_library=False)


def test_overview_and_auth_styles():
    seen = []
    t = tmdb.Tmdb("abc123", transport=httpx.MockTransport(client(seen)))
    assert t.overview(MOVIE, 603, "hu") == "Neo egy hacker..."
    assert t.overview(SERIES, 81189, "hu") == "Walter White kémiatanár..."
    assert t.overview(SERIES, 5, "hu") == ""  # TMDB does not know it
    assert t.overview(SERIES, 77, "hu", "tt0000077") == "IMDb alapján"
    assert seen[0].url.params["api_key"] == "abc123" and seen[0].url.params["language"] == "hu"
    assert seen[1].url.params["external_source"] == "tvdb_id"
    seen.clear()
    tmdb.Tmdb("eyJhbGciOi.x.y", transport=httpx.MockTransport(client(seen))).overview(MOVIE, 603, "hu")
    assert seen[0].headers["authorization"] == "Bearer eyJhbGciOi.x.y" and "api_key" not in seen[0].url.params


def test_fill_translates_once_and_falls_back():
    conn, lock, seen = db.connect(":memory:"), threading.Lock(), []
    hu, none, series = add(conn, MOVIE, 603), add(conn, MOVIE, 1), add(conn, SERIES, 81189)
    t = tmdb.Tmdb("k", transport=httpx.MockTransport(client(seen)))
    assert tmdb.fill(conn, lock, t, "hu") == 3
    assert tmdb.fill(conn, lock, t, "hu") == 0  # '' (no translation) is not asked again
    assert len(seen) == 3
    shown = {i: db.query_titles(conn, 0, title_id=i)[0]["overview"] for i in (hu, none, series)}
    assert shown == {hu: "Neo egy hacker...", none: "English text", series: "Walter White kémiatanár..."}


def test_fill_stops_on_bad_key_and_hides_it():
    conn, lock, seen = db.connect(":memory:"), threading.Lock(), []
    add(conn, MOVIE, 603), add(conn, MOVIE, 1)
    t = tmdb.Tmdb("secretkey", transport=httpx.MockTransport(client(seen, status=401)))
    assert tmdb.fill(conn, lock, t, "hu") == 0 and len(seen) == 1
    assert conn.execute("SELECT COUNT(*) FROM titles WHERE overview_tr_lang IS NULL").fetchone()[0] == 2
    ok, msg = t.check()
    assert not ok and msg == "hibás kulcs" and "secretkey" not in msg


def test_series_run_label_from_tmdb_then_sonarr():
    from app.db import series_run, hu_date
    assert hu_date("2027-01-12") == "2027. jan. 12." and hu_date(None) == ""
    cancelled = series_run({"tv_status": "Canceled", "tv_last": "2015-07-24"}, {"status": "ended"})
    assert cancelled == {"cls": "cancel", "label": "Elkaszálták", "source": "TMDB", "detail": "2015 óta nincs folytatás"}
    on = series_run({"tv_status": "Returning Series", "tv_next": "2027-01-12"}, {})
    assert (on["label"], on["detail"]) == ("Folytatódik", "következő rész: 2027. jan. 12.")
    assert series_run({"tv_status": "Returning Series"}, {})["detail"] == "új rész még nincs bejelentve"
    # no TMDB answer yet: Sonarr's status (it cannot tell cancelled from finished)
    ended = series_run({}, {"status": "ended", "lastAired": "2019-05-19T00:00:00Z"})
    assert (ended["label"], ended["detail"], ended["source"]) == ("Befejeződött", "2019", "Sonarr")
    assert series_run({}, {"status": "upcoming"})["label"] == "Készül"
    assert series_run({}, {}) is None


def test_fill_status_asks_due_series_and_stops_on_failure():
    import json
    import threading
    import httpx
    from app import db
    from app.tmdb import Tmdb, fill_status
    conn = db.connect(":memory:")
    for tvdb, tmdb_id in ((1, 60864), (2, 1399), (3, None)):
        db.upsert_title(conn, "series", {"tvdbId": tvdb, "title": f"S{tvdb}", "tmdbId": tmdb_id}, in_library=False)
    answers = {"/3/tv/60864": {"status": "Canceled", "last_air_date": "2015-07-24", "next_episode_to_air": None},
               "/3/tv/1399": {"status": "Returning Series", "next_episode_to_air": {"air_date": "2027-01-12"}}}
    asked = []

    def answer(req):
        asked.append(req.url.path)
        return httpx.Response(200, json=answers[req.url.path]) if req.url.path in answers else httpx.Response(500)

    client = Tmdb("k", transport=httpx.MockTransport(answer))
    assert fill_status(conn, threading.Lock(), client, now=1000.0) == 2  # S3 has no tmdbId: nothing to ask
    rows = {r[0]: r[1:] for r in conn.execute("SELECT title, tv_status, tv_next, tv_last FROM titles")}
    assert rows["S1"] == ("Canceled", None, "2015-07-24") and rows["S2"] == ("Returning Series", "2027-01-12", None)
    assert fill_status(conn, threading.Lock(), client, now=1000.0 + 6 * 86400) == 0  # nothing due within a week
    assert fill_status(conn, threading.Lock(), client, now=1000.0 + 8 * 86400) == 1  # running one again; cancelled: monthly
    answers.clear()
    assert fill_status(conn, threading.Lock(), client, now=1000.0 + 40 * 86400) == 0  # TMDB failing: stop, retry later
    assert json.loads(conn.execute("SELECT lookup_json FROM titles WHERE title='S1'").fetchone()[0])["tmdbId"] == 60864
