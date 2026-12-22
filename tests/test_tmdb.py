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
