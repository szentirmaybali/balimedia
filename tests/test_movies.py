import importlib
import logging

import httpx
import pytest

from app import config, db, ingest, movies, tmdb
from app.arr import MOVIE, SERIES, Prowlarr

DOGS = {"id": 64639, "title": "Straw Dogs", "original_title": "Straw Dogs", "release_date": "2011-09-16",
        "imdb_id": "tt0999913", "overview": "A couple…", "runtime": 110, "genres": [{"id": 1, "name": "Thriller"}],
        "production_companies": [{"name": "Screen Gems"}], "vote_average": 5.9,
        "poster_path": "/p.jpg", "backdrop_path": "/b.jpg"}
OLD_DOGS = {"id": 994, "title": "Straw Dogs", "original_title": "Straw Dogs", "release_date": "1971-11-25"}
SEARCH = {("Straw Dogs", "hu"): [dict(OLD_DOGS, title="Szalmakutyák"), dict(DOGS, title="Szalmakutyák")],
          ("Szalmakutyak", "hu"): [dict(OLD_DOGS, title="Szalmakutyák"), dict(DOGS, title="Szalmakutyák")],
          ("Parasite", "hu"): [{"id": 7, "title": "Élősködők", "original_title": "기생충", "release_date": "2019-05-30"}],
          ("Parasite", "en"): [{"id": 7, "title": "Parasite", "original_title": "기생충", "release_date": "2019-05-30"}],
          ("Straw", "hu"): [DOGS]}


def client(seen=None, status=200):
    def handler(req):
        if seen is not None:
            seen.append(req.url.path)
        if status != 200:
            return httpx.Response(status)
        p, q = req.url.path, req.url.params
        if p == "/3/find/tt0999913":
            return httpx.Response(200, json={"movie_results": [{"id": 64639}]})
        if p.startswith("/3/find/"):
            return httpx.Response(200, json={"movie_results": [], "tv_results": [{"id": 1}]})
        if p == "/3/search/movie":
            return httpx.Response(200, json={"results": SEARCH.get((q["query"], q["language"]), [])})
        if p == "/3/movie/64639":
            return httpx.Response(200, json=DOGS)
        if p == "/3/movie/7":
            return httpx.Response(200, json=SEARCH[("Parasite", "en")][0])
        return httpx.Response(404)
    return tmdb.Tmdb("secretkey", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("name,want", [
    ("Straw.Dogs.2011.1080p.BluRay.HuN-X", ("Straw Dogs", 2011)),
    ("Blade.Runner.2049.2017.2160p.UHD.BluRay-X", ("Blade Runner 2049", 2017)),
    ("2012.2009.1080p.BluRay-X", ("2012", 2009)),
    ("1917.2019.1080p-X", ("1917", 2019)),
    ("The Thing (1982) 1080p", ("The Thing", 1982)),
    ("Spider-Man.2002.REMASTERED.1080p-X", ("Spider-Man", 2002)),
    ("Web.of.Lies.2009.1080p-X", ("Web of Lies", 2009)),
    ("Film.1080p.BluRay.2011-X", None),  # the year comes after the technical part
    ("Film.Without.Year.1080p-X", None),
    ("Cadiz.vs.Gijon.2026.12.17.1080p", None),  # a date, not a year
    ("2012.1080p-X", None),
])
def test_name_and_year(name, want):
    assert movies.name_and_year(name) == want


def test_lookup_by_imdb_has_the_fields_the_app_reads():
    m = movies.TmdbMovies(client(), "hu").lookup("imdb:tt0999913")[0]
    assert (m["title"], m["year"], m["tmdbId"], m["imdbId"]) == ("Straw Dogs", 2011, 64639, "tt0999913")
    assert m["remotePoster"] == "https://image.tmdb.org/t/p/w500/p.jpg" and "id" not in m  # an id means "in the library"
    conn = db.connect(":memory:")
    t = db.query_titles(conn, 0, title_id=db.upsert_title(conn, MOVIE, m, in_library=False))[0]
    assert (t["status"], t["rating"], t["runtime"], t["genres"], t["studio"]) == ("new", 5.9, 110, ["Thriller"], "Screen Gems")
    assert t["fanart"] == "https://image.tmdb.org/t/p/w1280/b.jpg"


def test_lookup_by_name_wants_the_same_title_and_year():
    t = movies.TmdbMovies(client(), "hu")
    ids = lambda term: [m["tmdbId"] for m in t.lookup(term)]
    assert ids("Straw Dogs 2011") == [64639]  # not the 1971 one TMDB lists first
    assert ids("Szalmakutyak 2011") == [64639]  # translated title, accents dropped
    assert ids("Parasite 2020") == [7]  # English title of a foreign film, one year off
    assert ids("Parasite 2023") == []
    assert ids("Straw 2011") == []  # TMDB offers "Straw Dogs": close is not enough
    assert t.lookup("imdb:tt0000001") == []  # TMDB knows it as a series


def test_errors_do_not_carry_the_key(caplog):
    prowlarr = Prowlarr("http://p", "k", httpx.MockTransport(lambda req: httpx.Response(200, json=[
        {"guid": "g", "indexer": "TrackerA", "title": "Straw.Dogs.2011.1080p", "imdbId": 999913, "categories": [{"id": 2040}]}])))
    conn = db.connect(":memory:")
    with caplog.at_level(logging.DEBUG, logger="balimedia"):
        stats = ingest.run(conn, prowlarr, {MOVIE: movies.TmdbMovies(client(status=500))}, [1], sync_library=False)
    assert stats["errors"] == 1 and "HTTP 500" in caplog.text and "secretkey" not in caplog.text
    assert not db.has_release(conn, "g")  # tried again on the next poll


def test_ingest_follows_movies_only():
    asked = []

    def feed(req):
        asked.append(req.url.params["categories"])
        return httpx.Response(200, json=[
            {"guid": "m", "indexer": "TrackerA", "title": "Straw.Dogs.2011.1080p", "imdbId": 0, "categories": [{"id": 2040}]},
            {"guid": "s", "indexer": "TrackerA", "title": "Lawmen.S01.1080p", "imdbId": 5, "categories": [{"id": 5040}]}])
    conn = db.connect(":memory:")
    stats = ingest.run(conn, Prowlarr("http://p", "k", httpx.MockTransport(feed)),
                       {MOVIE: movies.TmdbMovies(client(), "hu")}, [1], sync_library=False)
    assert asked == ["2000"] and (stats["matched"], stats["errors"]) == (1, 0)
    assert db.has_release(conn, "m") and not db.has_release(conn, "s")


def test_configured_per_mode():
    own = config.Settings(mode="own", prowlarr_key="a", tmdb_key="t", indexer_ids=(1,))
    assert own.standalone and own.configured
    assert not config.Settings(mode="own", prowlarr_key="a", indexer_ids=(1,)).configured  # TMDB is a must here
    assert not config.Settings(mode="arr", prowlarr_key="a", tmdb_key="t", indexer_ids=(1,)).configured
    assert config.Settings().standalone


def test_standalone_pages(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    monkeypatch.setattr(main, "_options", lambda v: {"indexers": []})
    config.save(main.conn, {"radarr_url": "http://r:1", "radarr_key": "rk", "indexer_ids": [1]})
    main.reconfigure()
    assert not main.cfg.standalone and "Áttérés az önálló" in c.get("/settings").text  # set up before: an update leaves it alone
    c.post("/settings", data={"min_resolution": "1080"})
    assert not main.cfg.standalone
    c.post("/settings", data={"mode": "own", "prowlarr_url": "http://p:1", "prowlarr_key": "k", "tmdb_key": "t"})
    assert main.cfg.configured and main.cfg.standalone and list(main.libs) == [MOVIE, SERIES]
    assert (main.cfg.radarr_url, main.cfg.radarr_key) == ("http://r:1", "rk")  # kept

    film = db.upsert_title(main.conn, "movie", movies.as_lookup(DOGS), in_library=False)
    show = db.upsert_title(main.conn, "series", {"tvdbId": 1, "title": "Lawmen"}, in_library=False)
    for guid, tid in (("g1", film), ("g2", show)):
        db.add_release(main.conn, {"guid": guid, "indexer": "TrackerA", "title": "X.1080p.HUN-X"}, tid)
    main.conn.commit()
    home = c.get("/").text
    assert "Straw Dogs" in home and "Lawmen" not in home
    assert "Kérés" not in home and "Sorozatok" in home and "radarr" not in home.lower()
    assert c.get("/movies").status_code == 200 and "Straw Dogs" in c.get("/movies").text
    assert c.get("/hidden").status_code == 200
    assert "Lawmen" not in c.get("/series").text  # its release marks no episode
    for path in (f"/library/movie/{DOGS['id']}",):
        assert c.get(path).status_code == 404, path
    page = c.get(f"/title/{film}").text
    assert "X.1080p.HUN-X" in page and "Letöltés</button>" not in page and "adarr" not in page
    assert "Nincs beállítva a letöltő" in c.post(f"/titles/{film}/request").text  # no download client yet
    assert "nincs beállítva a letöltő" in c.post(f"/titles/{film}/grab", data={"guid": "g1"}).text
    assert c.post(f"/titles/{film}/episodes").status_code == 404
    assert c.post(f"/titles/{show}/request").headers.get("location") is None
    assert c.post(f"/titles/{film}/hidden").status_code == 200

    page = c.get("/settings").text.lower()
    assert "radarr" not in page and "sonarr" not in page
    c.post("/settings", data={"mode": "arr"})
    assert main.cfg.standalone  # no way back from the page
