import importlib
from types import SimpleNamespace

import httpx

from app import config, db, media, movies, shows, tmdb
from app.arr import SERIES
from app.jellyfin import Jellyfin
from app.plex import Plex
from tests.test_search import prowlarr

IMDB = "{ImdbId:tt16358384}"
TULSA = {"id": 153312, "name": "Tulsa King", "original_name": "Tulsa King", "first_air_date": "2022-11-13",
         "external_ids": {"imdb_id": "tt16358384", "tvdb_id": 413215},
         "seasons": [{"season_number": 0, "episode_count": 1, "air_date": None}, {"season_number": 3, "episode_count": 3, "air_date": "2025-09-21"},
                     {"season_number": 4, "episode_count": 4, "air_date": "2026-10-16"}, {"season_number": 5, "episode_count": 0, "air_date": None}]}
EPS = [("Mit tenne Dwight?", "W.W.D.D.", "2020-10-16"), ("2. epizód", "Blind Rooster", "2020-10-23"), ("3. epizód", "Square One", "2020-10-30"),
       ("4. epizód", "Exit Interview", "2199-12-18")]


def tmdb_shows(asked=None):
    def handler(req):
        p, q = req.url.path, req.url.params
        if asked is not None:
            asked.append((p, dict(q)))
        hu = q.get("language") == "hu"
        name = dict(TULSA, name="Tulsa királya" if hu else "Tulsa King")
        if p == "/3/search/tv":
            return httpx.Response(200, json={"results": [name] if q["query"].lower() == "tulsa king" else []})
        if p == "/3/search/movie":
            return httpx.Response(200, json={"results": [{"id": 153312, "title": "Tulsa a film", "release_date": "1949-01-01"}]})
        if p == "/3/tv/153312":
            return httpx.Response(200, json=name)
        if p.startswith("/3/tv/153312/season/"):
            return httpx.Response(200, json={"episodes": [{"episode_number": i + 1, "name": e[0 if hu else 1], "air_date": e[2]} for i, e in enumerate(EPS)]})
        return httpx.Response(404)
    return tmdb.Tmdb("secretkey", transport=httpx.MockTransport(handler))


def rel(title, imdb=16358384, indexer="TrackerA", **kw):
    return {"guid": title + indexer, "title": title, "imdbId": imdb, "indexer": indexer, "indexerId": 1, "seeders": 5, "size": 3e9,
            "publishDate": "2026-12-01T00:00:00Z", "infoUrl": None, "categories": [{"id": 5040}], **kw}


def test_search_and_episode_names():
    asked = []
    t = shows.TmdbShows(tmdb_shows(asked), "hu")
    hit = t.search(" Tulsa  King 2022")[0]
    assert (hit["tmdb_id"], hit["title"], hit["original"], hit["year"]) == (153312, "Tulsa királya", "Tulsa King", 2022)
    assert asked[0][1]["first_air_date_year"] == "2022"
    assert [s["n"] for s in t.seasons(153312)] == [4, 3, 0]  # newest first, specials last, the empty one left out
    assert [e["name"] for e in t.episodes(153312, 4)] == ["Mit tenne Dwight?", "Blind Rooster", "Square One", "Exit Interview"]
    before = len(asked)
    t.episodes(153312, 4)
    assert len(asked) == before and t.names(153312) == {"Tulsa királya", "Tulsa King"}


def test_for_search():
    for name, want in (("Law & Order: Special Victims Unit", "Law Order Special Victims Unit"), ("DC's Stargirl", "DCs Stargirl"),
                       ("9-1-1: Nashville", "9-1-1 Nashville"), ("Kés/alatt", "Kés alatt"), ("Szeplőtelen Jane", "Szeplőtelen Jane")):
        assert movies.for_search(name) == want


def test_belongs():
    names = {"Tulsa királya", "Tulsa King"}
    ok = lambda title, imdb=0: shows.belongs(rel(title, imdb), "tt16358384", names, 2022)
    assert ok("Anything.S01", 16358384) and not ok("Tulsa.King.S04", 99)  # the id decides
    assert ok("Tulsa.Kiralya.S04.1080p") and ok("Tulsa.King.2022.S04E01") and not ok("Tulsa.King.Extra.S04") and not ok("Tulsa King 2022-2026")


def test_season_view():
    row = lambda episodes, res=1080, peers=5: {"episodes": episodes, "resolution": res, "peers": peers, "name": "x", "indexer": "TrackerA"}
    eps = [{"n": n, "name": "x", "date": d} for n, d in ((1, "2020-01-01"), (2, "2020-01-02"), (3, "2020-01-03"), (4, "2199-01-01"), (5, ""))]
    fits = lambda r: r["resolution"] >= 1080
    states = lambda rels, have={}: [e["state"] for e in shows.season_view(4, eps, rels, fits, have, "2026-12-29")["eps"]]
    assert states([row("S04E01"), row("S04E02", 720)], {"S04E03": 720}) == ["get", "other", "have", "soon", "soon"]
    assert states([row("S03,S04"), row("S04E01")]) == ["get", "pack", "pack", "soon", "soon"]  # a pack of several seasons counts
    assert states([]) == ["none", "none", "none", "soon", "soon"]
    view = shows.season_view(4, eps, [row("S04E01", 2160), row("S04E11,S04E12"), row("S04")], fits, {}, "2026-12-29")
    assert view["unknown"] == ["S04E11", "S04E12"] and view["eps"][0]["best"] == 2160 and view["packs"] == 1


def app_with(monkeypatch, tmp_path, answers, asked):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1, 2], "language": "hu"})
    main.reconfigure()
    main.prowlarr = prowlarr(answers, asked)
    main.tmdb_client = tmdb_shows()
    for lib in main.libs.values():
        lib.client = main.tmdb_client
    return main, c


def test_series_page_search_and_follow(monkeypatch, tmp_path):
    asked = []
    many = [rel(f"Tulsa.King.S04E0{n}.{res}p.HUN-{g}") for n in (1, 2) for res in (720, 1080) for g in "ABCD"]  # 16: may not be all
    main, c = app_with(monkeypatch, tmp_path, {
        (1, IMDB): many, (2, IMDB): [rel("Tulsa.King.S03.1080p.HUN-X", indexer="TrackerB"), rel("Tulsa King teljes", indexer="TrackerB")],
        (1, "Tulsa King S03"): [rel("Tulsa.King.S03E01.1080p.HUN-X", imdb=0), rel("Other.Show.S03E01.1080p.HUN-X", imdb=0)]}, asked)
    page = c.get("/search?q=tulsa king").text
    assert "/show/153312" in page and "/movie/153312" in page and "Sorozatok" in page
    where = c.get("/show/153312").headers["location"]
    tid = int(where.rsplit("/", 1)[1])
    assert c.get("/show/153312").headers["location"] == where  # the same row again
    assert db.get_title(main.conn, tid)["ext_id"] == 413215

    seasons = c.get(f"/titles/{tid}/show").text
    assert seasons.index("4. évad") < seasons.index("3. évad") < seasons.index("Különkiadások") and "5. évad" not in seasons
    page = c.get(f"/titles/{tid}/show/4").text
    assert "Mit tenne Dwight?" in page and "Exit Interview" in page and "még nem ment le" in page and "Tulsa.King.S03" not in page
    assert "/grab" not in page
    assert (1, "Tulsa King S04") in asked and (2, "Tulsa King S04") not in asked  # by name only where the id gave too many
    asked.clear()
    page = c.get(f"/titles/{tid}/show/3").text
    assert "Tulsa.King.S03.1080p" in page and "Tulsa.King.S03E01" in page and "Other.Show" not in page
    assert (1, IMDB) not in asked  # the first search still counts
    assert "Tulsa King teljes" in c.get(f"/titles/{tid}/show/rest").text
    assert c.get(f"/titles/{tid}/show/x").status_code == 404

    assert "Tulsa King" not in c.get("/series").text  # found by a search: not new, not followed
    assert "Követve" in c.post(f"/titles/{tid}/follow", data={"on": 1}).text
    film = db.upsert_title(main.conn, "movie", {"tmdbId": 5, "title": "Varos Film"}, in_library=False)
    db.wait_for(main.conn, film, "", None)
    page = c.get("/requests").text
    assert page.index("Filmek</h2>") < page.index("Varos Film") < page.index("Sorozatok</h2>") < page.index("Tulsa King")
    assert "Tulsa King" in c.get("/").text and "Tulsa King" not in c.get("/series").text
    db.set_status(main.conn, tid, "have")
    main.conn.execute("UPDATE titles SET tv_status = 'Ended'")
    assert "Tulsa King" not in c.get("/requests").text  # it is among Saját média by now
    db.set_status(main.conn, tid, "new")
    assert db.get_title(main.conn, tid)["status"] == "new"
    assert main.conn.execute("SELECT COUNT(*) FROM releases WHERE sent = 1").fetchone()[0] == 0
    assert "Követve" not in c.post(f"/titles/{tid}/follow", data={"on": 0}).text
    assert "Tulsa King" not in c.get("/requests").text and "nincs várt sorozat" in c.get("/requests").text


def test_search_kind(monkeypatch, tmp_path):
    main, c = app_with(monkeypatch, tmp_path, {}, [])
    both = lambda url: ["/movie/153312" in (page := c.get(url).text), "/show/153312" in page]
    assert both("/search?q=tulsa king") == [True, True]
    assert both("/search?q=tulsa king&kind=series") == [False, True]
    assert both("/search?q=tulsa king") == [False, True]  # remembered
    assert "nincs ilyen sorozat" in c.get("/search?q=nincs").text and "keresés mindenben" in c.get("/search?q=nincs").text
    assert both("/search?q=tulsa king&kind=movie") == [True, False]
    assert both("/search?q=tulsa king&kind=") == [True, True] and both("/search?q=tulsa king&kind=x") == [True, True]


def test_a_tracker_that_is_down_is_named(monkeypatch, tmp_path):
    main, c = app_with(monkeypatch, tmp_path, {(1, IMDB): 500, (2, IMDB): [rel("Tulsa.King.S04E01.1080p.HUN-X")]}, [])
    config.set_raw(main.conn, "known_indexers", {"1": "TrackerA", "2": "TrackerB"})
    tid = int(c.get("/show/153312").headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/titles/{tid}/show/4").text
    assert "TrackerA most nem válaszolt" in page and "Tulsa.King.S04E01" in page


def test_players_give_the_episodes():
    jf = Jellyfin("http://j", "k", httpx.MockTransport(lambda req: httpx.Response(200, json={"Items": [
        {"SeriesId": "s1", "ParentIndexNumber": 4, "IndexNumber": 1, "IndexNumberEnd": 2, "Width": 1920, "Height": 1080},
        {"SeriesId": "s1", "ParentIndexNumber": 4, "IndexNumber": 3, "LocationType": "Virtual"}]
        if req.url.params["IncludeItemTypes"] == "Episode" else [
        {"Id": "s1", "Name": "Tulsa királya", "ProductionYear": 2022, "ProviderIds": {"Tmdb": "153312"}, "ImageTags": {"Primary": "x"}},
        {"Id": "s2", "Name": "Üres", "ProviderIds": {"Tmdb": "5"}}]})))
    plex_answers = {"/library/sections": {"Directory": [{"key": "1", "type": "movie"}, {"key": "2", "type": "show"}]}}

    def plex(req):
        if req.url.params.get("type") == "4":
            return httpx.Response(200, json={"MediaContainer": {"Metadata": [
                {"grandparentRatingKey": "9", "parentIndex": 4, "index": 1, "Media": [{"width": 3840, "height": 2160}]},
                {"grandparentRatingKey": "9", "parentIndex": 4, "index": 2, "Media": [{"width": 1280, "deletedAt": 1}]}]}})
        return httpx.Response(200, json={"MediaContainer": plex_answers.get(req.url.path, {"Metadata": [
            {"ratingKey": "9", "title": "Tulsa King", "year": 2022, "addedAt": 1, "Guid": [{"id": "tmdb://153312"}]}]})})
    a = media.shows(jf.shows(), "jellyfin")
    b = media.shows(Plex("http://p", "k", httpx.MockTransport(plex)).shows(), "plex")
    assert [(i["ext_id"], i["eps"]) for i in a] == [(153312, {"S04E01": 1080, "S04E02": 1080})]
    assert [(i["ext_id"], i["eps"]) for i in b] == [(153312, {"S04E01": 2160})]
    assert len(media.merge([a, b])) == 1


def test_series_on_the_disk(monkeypatch, tmp_path):
    main, c = app_with(monkeypatch, tmp_path, {}, [])
    tid = int(c.get("/show/153312").headers["location"].rsplit("/", 1)[1])
    film = db.upsert_title(main.conn, "movie", {"tmdbId": 153312, "title": "Tulsa a film"}, in_library=False)  # the same number, another thing
    show = {"Id": "s1", "Name": "Tulsa királya", "ProviderIds": {"Tmdb": "153312"}, "Episodes": [{"s": 4, "e": 1, "to": None, "w": 1920, "h": 1080}]}
    with main.lock:  # the overview is being translated in the background
        config.save(main.conn, {"show_folder": str(tmp_path)})
    main.cfg = config.load(main.conn)
    main.players = [SimpleNamespace(name="p", label="P", movies=lambda: [], shows=lambda: [show])]
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "have" and db.get_title(main.conn, film)["status"] == "new"
    assert f'href="/title/{tid}"' in c.get("/media").text and "1 rész" in c.get("/media").text
    assert "1 / 4 megvan" in c.get(f"/titles/{tid}/show").text and "megvan · 1080p" in c.get(f"/titles/{tid}/show/4").text
    assert "Követés" in c.get(f"/title/{tid}").text
    main._collection.append(dict(main._collection[0], ext_id=main.conn.execute("SELECT ext_id FROM titles WHERE id = ?", (tid,)).fetchone()[0], title="Másik"))
    assert [i["href"] for i in main.my_media(None, "series")][-1].startswith("/show/")  # its TMDB id is the TVDB id of the first: not the same series
    main.players[0].shows = lambda: []
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "new"
