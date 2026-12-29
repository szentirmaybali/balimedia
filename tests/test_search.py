import importlib
import json

import httpx
import pytest

from app import config, db, movies, tmdb
from app.arr import MOVIE, Prowlarr

TOY = {"id": 862, "title": "Toy Story", "original_title": "Toy Story", "release_date": "1995-11-22", "imdb_id": "tt0114709",
       "poster_path": "/t.jpg", "overview": "Toys."}
BLADE = {"id": 9, "title": "Blade Runner 2049", "original_title": "Blade Runner 2049", "release_date": "2017-10-04"}


def tmdb_movies(asked=None):
    def handler(req):
        p, q = req.url.path, req.url.params
        if asked is not None:
            asked.append((p, dict(q)))
        if p == "/3/search/movie":
            if q["query"] == "Toy Story":
                return httpx.Response(200, json={"results": [dict(TOY, title="Játékháború")]})
            return httpx.Response(200, json={"results": [BLADE] if q["query"] == "Blade Runner 2049" else []})
        if p == "/3/movie/862":
            return httpx.Response(200, json=dict(TOY, title="Játékháború") if q["language"] == "hu" else TOY)
        return httpx.Response(404)
    return movies.TmdbMovies(tmdb.Tmdb("secretkey", transport=httpx.MockTransport(handler)), "hu")


def rel(guid, title, imdb=114709, indexer="TrackerA", **kw):
    return {"guid": guid, "title": title, "imdbId": imdb, "indexer": indexer, "indexerId": 1, "seeders": 5, "size": 8e9,
            "publishDate": "2020-01-01T00:00:00Z", "infoUrl": None, "categories": [{"id": 2040}], **kw}


def prowlarr(answers, asked=None):
    """answers: (indexer id, query) -> list, or an HTTP status"""
    def handler(req):
        q = req.url.params
        if asked is not None:
            asked.append((int(q["indexerIds"]), q["query"]))
        a = answers.get((int(q["indexerIds"]), q["query"]), [])
        return httpx.Response(a) if isinstance(a, int) else httpx.Response(200, json=a)
    return Prowlarr("http://p", "k", httpx.MockTransport(handler))


def test_search_uses_the_typed_year_unless_it_is_the_title():
    asked = []
    t = tmdb_movies(asked)
    hit = t.search("  Toy   Story 1995 ")[0]
    assert (hit["tmdb_id"], hit["title"], hit["original"], hit["year"]) == (862, "Játékháború", "Toy Story", 1995)
    assert asked[0][1]["primary_release_year"] == "1995" and asked[0][1]["language"] == "hu"
    assert t.search("Blade Runner 2049")[0]["tmdb_id"] == 9
    assert t.search("Nincs Ilyen") == []


@pytest.mark.parametrize("name,pack", [
    ("Toy.Story.Collection.mHD.1080p.HuN-X", True), ("Toy.Story.Pack.1995-2014.1080p-X", True),
    ("Toy.Story.1995.1080p-X", False), ("Packed.2012.1080p-X", False)])
def test_is_pack(name, pack):
    assert movies.is_pack(name) == pack


IMDB = "{ImdbId:tt0114709}"
TITLE = {"imdb": "tt0114709", "year": 1995, "ext_id": 862, "title": "Toy Story"}


def test_find_releases_by_imdb_then_by_title():
    asked = []
    p = prowlarr({
        (1, IMDB): [rel("a", "Toy.Story.1995.1080p.HuN-X"), rel("odd", "Jatekhaboru 1080p HUN")],
        (3, IMDB): 500,
        (2, "Játékháború 1995"): [rel("b", "Jatekhaboru.1995.720p.HuN-X", imdb=0), rel("c", "Toy.Story.5.2026.1080p", imdb=99),
                                  rel("d", "Toy.Story.2.1999.1080p", imdb=0)],
    }, asked)
    found, failed = movies.find_releases(p, tmdb_movies(), TITLE, {1: [2000], 2: [2000], 3: [2000]})
    assert [r["guid"] for r in found] == ["a", "odd", "b"] and failed == [3]
    assert (1, "Toy Story 1995") not in asked and (3, "Toy Story 1995") not in asked  # only where the id found nothing
    assert (2, "Toy Story 1995") in asked


def test_found_releases_stay_off_the_new_list_until_they_are_in_the_feed():
    conn = db.connect(":memory:")
    tid = db.upsert_title(conn, MOVIE, movies.as_lookup(TOY), in_library=False)
    r = rel("a", "Toy.Story.1995.1080p.HuN-X")
    db.add_found(conn, r, tid)
    db.add_found(conn, dict(r, seeders=9), tid)
    assert db.query_titles(conn, 0) == [] and db.nfo_todo(conn, ["TrackerA"], 10) == []
    assert db.query_titles(conn, 0, title_id=tid)[0]["best"] == 1080
    assert [x["peers"] for x in db.releases_of(conn, tid)] == [9]
    db.in_feed(conn, "a")
    assert len(db.query_titles(conn, 0)) == 1
    db.add_found(conn, r, tid)  # searching again does not take it off the list
    assert len(db.query_titles(conn, 0)) == 1


def test_an_older_database_gets_the_new_columns(tmp_path):
    path = str(tmp_path / "old.db")
    conn = db.connect(path)
    tid = db.upsert_title(conn, MOVIE, movies.as_lookup(TOY), in_library=False)
    db.add_release(conn, rel("a", "Toy.Story.1995.1080p.HuN-X"), tid)
    conn.execute("ALTER TABLE releases DROP COLUMN feed")
    conn.execute("ALTER TABLE releases DROP COLUMN peers")
    conn.commit(), conn.close()
    assert len(db.query_titles(db.connect(path), 0)) == 1


def test_search_pages(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "own", "prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1, 2]})
    config.set_raw(main.conn, "known_indexers", {"1": "TrackerA", "2": "TrackerB"})
    main.reconfigure()
    main.libs[MOVIE] = tmdb_movies()
    main.libs.pop("series")  # its searches would go out to the real TMDB
    monkeypatch.setattr(main, "translate", lambda: None)
    asked = []
    main.prowlarr = prowlarr({(1, IMDB): [rel("lo", "Toy.Story.1995.720p.HuN-X", seeders=90),
                                          rel("en", "Toy.Story.1995.2160p-X"), rel("few", "Toy.Story.1995.1080p.HuN-Y", seeders=2),
                                          rel("hi", "Toy.Story.1995.1080p.HuN-Z", seeders=50),
                                          rel("p", "Toy.Story.Collection.1080p.HuN-Z", seeders=1)], (2, IMDB): 500}, asked)
    assert 'action="/search"' in c.get("/").text
    page = c.get("/search", params={"q": "Toy Story"}).text
    assert "Játékháború" in page and "/movie/862" in page and "<small>Toy Story</small>" in page  # seen without hovering
    assert '"&gt;&lt;b&gt;' in c.get("/search", params={"q": '"><b>'}).text or "&#34;&gt;" in c.get("/search", params={"q": '"><b>'}).text

    url = c.get("/movie/862").headers["location"]
    assert c.get("/movie/862").headers["location"] == url  # one row, however often it is opened
    assert c.get("/movie/5").status_code == 404
    tid = url.rsplit("/", 1)[1]
    assert f"/titles/{tid}/releases" in c.get(url).text
    table = c.get(f"/titles/{tid}/releases").text
    order = [table.index(n) for n in ("HuN-Z", "HuN-Y", "Collection", "2160p-X", "720p")]
    assert order == sorted(order)  # fitting ones first (most shared on top), the rest after
    assert "TrackerB most nem válaszolt" in table and "csomag" in table
    db.add_found(main.conn, rel("b1", "Toy.Story.1995.1080p.HuN-FromB", indexer="TrackerB"), int(tid))
    page = c.get(url, params={"tracker": "TrackerB"}).text  # the tabs filter the table, and stay selected
    assert 'href="?tracker=TrackerA#kiadasok"' in page and "HuN-FromB" in page and "HuN-Z" not in page
    table = c.get(f"/titles/{tid}/releases").text
    assert "HuN-FromB" in table and "HuN-Z" not in table
    main.conn.execute("DELETE FROM releases WHERE guid = 'b1'")
    db.add_release(main.conn, rel("x", "Other.2020.1080p", indexer="TrackerB"), None)
    assert "a többi trackeren 5 kiadás van" in c.get(f"/titles/{tid}/releases").text
    assert "HuN-Z" in c.get(url, params={"tracker": ""}).text
    n = len(asked)
    main.prowlarr = prowlarr({}, asked)
    c.get(f"/titles/{tid}/releases")  # a tracker failed: asked again
    m = len(asked)
    c.get(f"/titles/{tid}/releases")  # all answered: from the database now
    assert m > n and len(asked) == m
    assert "Toy Story" not in c.get("/movies").text

    config.save(main.conn, {"mode": "arr", "radarr_key": "r", "sonarr_key": "s", "radarr_profile": 1, "radarr_root": "/m",
                            "sonarr_profile": 1, "sonarr_root": "/t"})
    main.reconfigure()
    for path in ("/search", "/movie/862", f"/titles/{tid}/releases"):
        assert c.get(path).status_code == 404


def test_a_mistyped_title_is_found():
    from app import movies
    films = [{"id": 1, "title": "The Passenger", "popularity": 30}, {"id": 2, "title": "The Passage", "popularity": 5},
             {"id": 3, "title": "Az utas", "original_title": "The Passenger", "popularity": 1}, {"id": 4, "title": "The Passing Bells", "popularity": 90}]
    asked = []

    def search(text):  # like TMDB: every word must be the beginning of a word of the title
        asked.append(text)
        names = lambda f: f"{f['title']} {f.get('original_title', '')}".lower().split()
        return [f for f in films if all(any(n.startswith(w) for n in names(f)) for w in text.lower().split())]
    find = lambda text: [f["id"] for f in movies.typo_proof(search, text, search(text))]
    assert find("the passanger")[0] == 1 and find("the passanger")[-1] == 4  # the best known one, but the least alike
    asked.clear()
    assert find("The Passenger") == [1, 3] and len(asked) == 1  # nothing mistyped: one question
    films[:] = [dict(f, title="Passenger") for f in films[:1]]
    assert find("passanger") == [1]
    assert find("xqzvbnk") == [] and find("xq") == []

    def broken(text):
        raise movies.TmdbError("TMDB: down")
    assert movies.typo_proof(broken, "passanger", [{"id": 9, "title": "Other"}]) == [{"id": 9, "title": "Other"}]


def test_a_search_looks_in_every_category():
    import httpx
    from app.arr import Prowlarr
    asked, answers = [], {}

    def handler(req):
        cats = tuple(int(c) for c in req.url.params.get_list("categories"))
        asked.append(cats)
        return httpx.Response(200, json=[{"guid": g} for g in answers.get(cats, [])])
    p = Prowlarr("http://p", "k", transport=httpx.MockTransport(handler))
    answers[(5000, 100007)] = ["english"]
    assert [r["guid"] for r in p.search_tv("Show S02", 1, [100007])] == ["english"] and asked == [(5000, 100007)]
    asked.clear()
    answers[(5000, 100007)], answers[(100007,)] = [str(n) for n in range(15)], ["3", "own language"]
    found = [r["guid"] for r in p.search_tv("Show S02", 1, [100007])]  # full: what the user chose must not be missing
    assert len(found) == 16 and "own language" in found and asked == [(5000, 100007), (100007,)]
    asked.clear()
    assert p.search_movie("Film 2020", 1, []) == [] and asked == [(2000,)]
