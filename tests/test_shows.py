import importlib
import logging

import httpx
import pytest

from app import config, db, ingest, shows, tmdb
from app.arr import MOVIE, SERIES, Prowlarr


def show(id, name, first, original=None, **kw):
    return {"id": id, "name": name, "original_name": original or name, "first_air_date": first, **kw}


BULLE = show(41, "The Last Cop", "2010-04-12", "Der letzte Bulle", overview="Cop.", poster_path="/p.jpg", backdrop_path="/b.jpg",
             vote_average=7.5, genres=[{"name": "Crime"}], networks=[{"name": "SAT.1"}], episode_run_time=[],
             last_episode_to_air={"runtime": 44}, seasons=[{"season_number": n} for n in (0, 1, 2)],
             external_ids={"imdb_id": "tt1572000", "tvdb_id": 158991})
ALL = [BULLE, show(1, "Making Magic", "2019-01-01"), show(2, "Making Magic", "2026-12-01"), show(3, "Making Magic", ""),
       show(4, "Making Magic", "2199-01-01"), show(5, "Tracker", "2024-02-11"), show(6, "Tracker", "2001-01-01"),
       show(7, "Yellowstone 1923", "2022-12-18"), show(8, "Justice League", "2001-11-17")]


def client(status=200):
    def handler(req):
        p, q = req.url.path, req.url.params
        if status != 200:
            return httpx.Response(status)
        if p == "/3/search/tv":
            hits = [dict(s, name="Az utolsó zsaru") if s["id"] == 41 and q["language"] == "hu" else s for s in ALL]
            words = q["query"].lower().split()
            hits = [s for s in hits if any(w in (s["name"] + " " + s["original_name"]).lower() for w in words)
                    and q.get("first_air_date_year", s["first_air_date"][:4]) == s["first_air_date"][:4]]
            return httpx.Response(200, json={"results": hits})
        if p.startswith("/3/tv/"):
            return httpx.Response(200, json=next((s for s in ALL if s["id"] == int(p.rsplit("/", 1)[1])), {}))
        return httpx.Response(200, json={
            "/3/find/tt1572000": {"tv_results": [{"id": 41}]}, "/3/find/tt0000002": {"tv_episode_results": [{"id": 99, "show_id": 41}]},
            "/3/find/tt0000003": {"movie_results": [{"id": 5}]}}.get(p, {}))
    return tmdb.Tmdb("secretkey", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("name,want", [
    ("Tracker.2024.S04E06.Blind.Spot.1080p.HUN-AWS", "Tracker 2024"), ("Az utolsó zsaru S05 1080p HUN", "Az utolsó zsaru"),
    ("Oz S01-S06", "Oz"), ("Beyond.the.Bar.S01.(2025).1080p", "Beyond the Bar"), ("9-1-1.Nashville.S02E02.HUN", "9-1-1 Nashville"),
    ("Futball-La.Liga.Sevilla.vs.Racing.Santander.2026.12.19.1080p.HUN-X", None), ("Jimmy.Kimmel.2026.12.17.Viola.Davis.720p", None),
    ("UFC 323 - Dvalishvili vs Yan 2 2025.12.07 1080p", None), ("Darts.2027.World.Darts.Championship.Day07.Part01.1080p", None),
    ("Dragon.Ball.Z.001-291.1080p.HUN", None), ("S01E01.1080p", None)])
def test_name_of(name, want):
    assert shows.name_of(name) == want


def test_lookup_by_imdb_has_the_fields_the_app_reads():
    t = shows.TmdbShows(client(), "hu")
    m = t.lookup("imdb:tt1572000")[0]
    assert (m["title"], m["year"], m["tvdbId"], m["tmdbId"], m["imdbId"]) == ("The Last Cop", 2010, 158991, 41, "tt1572000")
    conn = db.connect(":memory:")
    row = db.query_titles(conn, 0, title_id=db.upsert_title(conn, SERIES, m, in_library=False))[0]
    assert (row["status"], row["rating"], row["runtime"], row["genres"], row["studio"], row["seasons"]) == ("new", 7.5, 44, ["Crime"], "SAT.1", 2)
    assert t.lookup("imdb:tt0000002")[0]["tmdbId"] == 41  # an episode's id
    assert t.lookup("imdb:tt0000003") == []  # that is a movie


def test_lookup_by_name_wants_the_same_name(caplog):
    ids = lambda term: [m["tmdbId"] for m in shows.TmdbShows(client(), "hu").lookup(term)]
    assert ids("Az utolso zsaru") == [41] and ids("Der letzte Bulle") == [41]
    with caplog.at_level(logging.INFO, logger="balimedia"):
        assert ids("Making Magic") == [2]  # the newest that has started, not the announced or undated one
    assert "4 series are called Making Magic" in caplog.text
    assert ids("Tracker 2024") == [5] and ids("Tracker 2002") == [6] and ids("Yellowstone 1923") == [7]
    assert ids("Futball La Liga") == [] and ids("League") == []  # close is not enough


def test_a_series_without_a_tvdb_id_keeps_its_row():
    conn = db.connect(":memory:")
    m = shows.as_lookup(ALL[5])
    tid = db.upsert_title(conn, SERIES, m, in_library=False)
    assert db.get_title(conn, tid)["ext_id"] == -5
    assert db.upsert_title(conn, SERIES, dict(m, tvdbId=777), in_library=False) == tid  # TMDB has learnt it since
    asked = []
    tm = tmdb.Tmdb("k", transport=httpx.MockTransport(lambda r: asked.append(r.url.path) or httpx.Response(200, json={"overview": "Szöveg"})))
    assert tm.overview(SERIES, -5, "hu") == "Szöveg" and asked == ["/3/tv/5"]


def feed(*names, imdb=0):
    return [{"guid": n, "indexer": "TrackerA", "title": n, "imdbId": imdb, "categories": [{"id": 5040}], "publishDate": "2026-12-28T10:00:00Z",
             "size": 1e9, "infoUrl": None} for n in names]


def test_ingest_leaves_sports_out():
    items = feed("Tracker.2024.S04E06.1080p.HUN-X", "Unknown.Thing.S01.1080p.HUN-X") + \
        feed("NFL-Detroit.Lions.vs.New.York.Giants.2026.12.28.1080p.HUN-X", imdb=1572000)  # a real id of a series, and still a match
    p = Prowlarr("http://p", "k", httpx.MockTransport(lambda req: httpx.Response(200, json=items)))
    conn = db.connect(":memory:")
    for _ in range(2):
        stats = ingest.run(conn, p, {SERIES: shows.TmdbShows(client(), "hu")}, [1], language="hu", sync_library=False)
    assert (stats["skipped"], stats["new"]) == (1, 0)
    assert [t["title"] for t in db.query_titles(conn, 1080, language="hu")] == ["Tracker"]
    assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 2


def test_series_pages(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "own", "prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1], "qbit_password": "x"})
    main.reconfigure()
    assert list(main.libs) == [MOVIE, SERIES]
    tid = db.upsert_title(main.conn, SERIES, shows.as_lookup(BULLE), in_library=False)
    db.add_release(main.conn, feed("The.Last.Cop.S05E01.1080p.HUN-X")[0], tid)
    sport = db.upsert_title(main.conn, SERIES, shows.as_lookup(ALL[8]), in_library=False)
    db.add_release(main.conn, feed("Futball-La.Liga.X.vs.Y.2026.12.19.1080p.HUN-X")[0], sport)  # stored in the other mode
    for path in ("/", "/series"):
        page = c.get(path).text
        assert "The Last Cop" in page and "Justice League" not in page and 'href="/series"' in page
    page = c.get(f"/title/{tid}").text
    assert "SAT.1" in page and "Évadok" in page and "/seasons" not in page
    assert "/grab" not in page and f"/titles/{tid}/show" in page  # downloading comes later
    assert c.post(f"/titles/{tid}/request").status_code == 404 and c.get("/episodes").status_code == 303
    c.post(f"/titles/{tid}/hidden")
    assert "The Last Cop" not in c.get("/series").text and "The Last Cop" in c.get("/hidden").text
