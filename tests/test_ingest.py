import httpx

from app import db, ingest
from app.arr import MOVIE, SERIES, Library, Prowlarr, imdb_of, kind_of, resolution_of

RELEASES = {
    1: [
        {"guid": "g1", "indexer": "TrackerB", "title": "Straw.Dogs.2011.1080p.BluRay-X",
         "imdbId": 999913, "categories": [{"id": 2040}]},
        {"guid": "g2", "indexer": "TrackerB", "title": "Straw.Dogs.2011.720p.BluRay-X",
         "imdbId": 999913, "categories": [{"id": 2040}]},
        {"guid": "g3", "indexer": "TrackerB", "title": "Lawmen.Bass.Reeves.S01.1080p-Y",
         "imdbId": 15399640, "categories": [{"id": 5040}]},
        {"guid": "g4", "indexer": "TrackerB", "title": "Futball.Cadiz.vs.Gijon.2026.12.17",
         "imdbId": 30447055, "categories": [{"id": 5040}]},
        {"guid": "g5", "indexer": "TrackerB", "title": "Some.Album-2026",
         "imdbId": 0, "categories": [{"id": 3010}]},
    ]
}
MOVIE_HIT = {"title": "Straw Dogs", "year": 2011, "tmdbId": 64639, "imdbId": "tt0999913"}
SERIES_HIT = {"title": "Lawmen: Bass Reeves", "year": 2023, "tvdbId": 416503, "imdbId": "tt15399640"}


def make_clients(library_movies=(), calls=None, library_series=(), episodes=(), queue=()):
    calls = calls if calls is not None else []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        p, q = req.url.path, req.url.params
        if p == "/api/v1/search":
            return httpx.Response(200, json=RELEASES.get(int(q["indexerIds"]), []))
        if p == "/api/v3/movie/lookup":
            return httpx.Response(200, json=[MOVIE_HIT] if q["term"] == "imdb:tt0999913" else [])
        if p == "/api/v3/series/lookup":
            return httpx.Response(200, json=[SERIES_HIT] if q["term"] == "imdb:tt15399640" else [])
        if p == "/api/v3/parse":
            return httpx.Response(200, json={"parsedEpisodeInfo": {"seriesTitle": "Futball"}})
        if p == "/api/v3/movie":
            return httpx.Response(200, json=[
                {"id": 100 + n, "tmdbId": i, "hasFile": has, "movieFile": {"quality": {"quality": {"resolution": 1080}}}}
                for n, (i, has) in enumerate((x if isinstance(x, tuple) else (x, True)) for x in library_movies)])
        if p == "/api/v3/series":
            return httpx.Response(200, json=[{"id": 200, "tvdbId": i, "statistics": {"episodeFileCount": 1}}
                                             for i in library_series])
        if p == "/api/v3/queue":
            return httpx.Response(200, json={"records": [{"episodeId": e} for e in queue]})
        if p == "/api/v3/episode":
            return httpx.Response(200, json=list(episodes))
        return httpx.Response(404)

    t = httpx.MockTransport(handler)
    return Prowlarr("http://p", "k", t), {
        MOVIE: Library(MOVIE, "http://r", "k", t),
        SERIES: Library(SERIES, "http://s", "k", t),
    }


def test_helpers():
    assert imdb_of({"imdbId": 92325}) == "tt0092325"
    assert imdb_of({"imdbId": 0}) is None
    assert kind_of({"categories": [{"id": 2040}, {"id": 100037}]}) == MOVIE
    assert kind_of({"categories": [{"id": 5040}]}) == SERIES
    assert kind_of({"categories": [{"id": 6000}]}) is None


def test_ingest_groups_releases_and_skips_unmatched():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    stats = ingest.run(conn, prowlarr, libs, [1])

    assert stats == {"seen": 5, "new": 4, "matched": 3, "unmatched": 1, "skipped": 0, "errors": 0}
    titles = db.query_titles(conn, 0)
    assert {t["title"] for t in titles} == {"Straw Dogs", "Lawmen: Bass Reeves"}
    straw = next(t for t in titles if t["kind"] == MOVIE)
    assert len(db.releases_of(conn, straw["id"])) == 2 and straw["status"] == "new"
    assert straw["best"] == 1080


def test_second_poll_adds_nothing_and_skips_lookups():
    conn = db.connect(":memory:")
    calls = []
    prowlarr, libs = make_clients(calls=calls)
    ingest.run(conn, prowlarr, libs, [1])
    calls.clear()
    stats = ingest.run(conn, prowlarr, libs, [1])
    assert stats["new"] == 0
    assert not [c for c in calls if c[1].endswith("/lookup")]


def test_library_sync_marks_have():  # in Radarr with a file
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients(library_movies=[64639])
    ingest.run(conn, prowlarr, libs, [1])
    movie = db.query_titles(conn, 0, kind=MOVIE)[0]
    assert movie["status"] == "have"


def test_add_builds_radarr_and_sonarr_bodies():
    bodies = []

    def handler(req):
        import json
        bodies.append((req.url.path, json.loads(req.content)))
        return httpx.Response(201, json={})

    t = httpx.MockTransport(handler)
    Library(MOVIE, "http://r", "k", t).add(MOVIE_HIT, 4, "/movies")
    Library(SERIES, "http://s", "k", t).add(SERIES_HIT, 4, "/tv", "firstSeason")
    (mp, mb), (sp, sb) = bodies
    assert mp == "/api/v3/movie" and mb["addOptions"] == {"searchForMovie": True}
    assert mb["rootFolderPath"] == "/movies" and mb["qualityProfileId"] == 4
    assert sp == "/api/v3/series" and sb["addOptions"]["monitor"] == "firstSeason"


def test_resolution_of():
    assert resolution_of("Movie.2026.2160p.WEB.h265-X") == 2160
    assert resolution_of("Show.S01.4K.HDR-X") == 2160
    assert resolution_of("Egy kiraly elete 1080i") == 1080
    assert resolution_of("Show.S01E01.720p.WEB-DL") == 720
    assert resolution_of("Old.Movie.1999.DVDRip.XviD") == 480
    assert resolution_of("Show.S01E01.HUN.WEB") == 0
    assert resolution_of("Movie.10800p.fake") == 0


def test_min_resolution_filters_titles():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    ingest.run(conn, prowlarr, libs, [1])
    # Straw Dogs has 1080p + 720p, Lawmen has 1080p; at 2160 nothing qualifies
    assert {t["title"] for t in db.query_titles(conn, 1080)} == {"Straw Dogs", "Lawmen: Bass Reeves"}
    assert db.query_titles(conn, 2160) == []


def test_is_hungarian():
    from app.arr import is_hungarian
    assert is_hungarian("Straw.Dogs.2011.1080p.BluRay.DDP5.1.x264.HuN-TRiNiTY")
    assert is_hungarian("Eureka.S01-S05.COMPLETE.HUN.720p.BluRay.x264-TOXI")
    assert is_hungarian("Movie.2026.Hungarian.1080p")
    assert not is_hungarian("Timberlake.S01E03.720p.ATVP.WEB-DL.DD+5.1.Atmos.H.264-playWEB")
    assert not is_hungarian("Hunters.S01.1080p-X")
    assert not is_hungarian("Crappy.Birthday.to.You.2026.DV.2160p.WEB.h265-EDITH")


def test_language_filter():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    ingest.run(conn, prowlarr, libs, [1])
    assert db.query_titles(conn, 0, language="hu") == []  # fixture names carry no language tag
    assert len(db.query_titles(conn, 0, language="")) == 2  # any language
    conn.execute("UPDATE releases SET langs = ',de,hu,' WHERE guid = 'g2'")  # the 720p Straw Dogs
    assert [t["title"] for t in db.query_titles(conn, 0, language="hu")] == ["Straw Dogs"]
    assert [t["title"] for t in db.query_titles(conn, 0, language="de")] == ["Straw Dogs"]
    assert db.query_titles(conn, 0, language="fr") == []
    assert db.query_titles(conn, 1080, language="hu") == []  # its HUN release is only 720p


def ep(id_, season, number, has_file, monitored=True):
    return {"id": id_, "seasonNumber": season, "episodeNumber": number, "hasFile": has_file, "monitored": monitored}


def test_library_sync_movie_states():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients(library_movies=[(64639, False)])
    ingest.run(conn, prowlarr, libs, [1])
    movie = db.query_titles(conn, 0, kind=MOVIE)[0]
    assert movie["status"] == "requested" and movie["arr_id"] == 100  # in Radarr, no file yet
    # removed from Radarr later -> back to new
    _, libs2 = make_clients()
    from app import library
    library.sync(conn, libs2)
    assert db.query_titles(conn, 0, kind=MOVIE)[0]["status"] == "new"


def test_new_episodes_from_tracker_release():
    # Lawmen (tvdb 416503) is in Sonarr; S01E01 on disk, S01E02 missing, S01E03 downloading, S01E04 unmonitored
    conn = db.connect(":memory:")
    episodes = [ep(1, 1, 1, True), ep(2, 1, 2, False), ep(3, 1, 3, False), ep(4, 1, 4, False, monitored=False)]
    prowlarr, libs = make_clients(library_series=[416503], episodes=episodes, queue=[3])
    ingest.run(conn, prowlarr, libs, [1])
    t = db.query_titles(conn, 0, kind=SERIES)[0]
    assert t["status"] == "have" and t["missing"] == ["S01E02"] and t["queued"] == ["S01E03"]
    assert t["new_eps"] == ["S01E02"]  # the fixture release is the S01 pack, which covers it
    rel = db.releases_of(conn, t["id"])[0]
    assert rel["episodes"] == "S01" and db.release_state(t, rel) == "get"


def test_release_state():
    have_movie = {"kind": "movie", "status": "have", "arr_id": 1, "file_res": 1080}
    assert db.release_state(have_movie, {"resolution": 1080}) == "have"
    assert db.release_state(have_movie, {"resolution": 2160}) == "get"
    series = {"kind": "series", "status": "have", "arr_id": 1, "missing": ["S04E05"], "queued": ["S04E06"]}
    assert db.release_state(series, {"episodes": "S04E05"}) == "get"
    assert db.release_state(series, {"episodes": "S04E06"}) == "queued"
    assert db.release_state(series, {"episodes": "S04E01"}) == "have"
    assert db.release_state({"kind": "series", "status": "new"}, {"episodes": "S01"}) == "get"


def test_latest_asks_movies_and_series_separately_with_chosen_categories():
    calls = []

    def handler(req):
        calls.append(sorted(int(c) for c in req.url.params.get_list("categories")))
        return httpx.Response(200, json=[{"guid": "same", "title": "X"}, {"guid": f"g{len(calls)}", "title": "Y"}])

    p = Prowlarr("http://p", "k", httpx.MockTransport(handler))
    rels = ingest.latest(p, 1, {"series": [100007, 100041]})
    assert calls == [[2000], [100007, 100041]]  # movies fall back to the standard group
    assert [r["guid"] for r in rels] == ["same", "g1", "g2"]  # merged, no duplicates
    calls.clear()
    ingest.latest(p, 1, None)
    assert calls == [[2000], [5000]]


def test_marked_categories_count_as_our_language():
    conn = db.connect(":memory:")
    feed = [{"guid": "hu1", "indexer": "TrackerB", "title": "Capone 1080p REMUX", "imdbId": 0,
             "categories": [{"id": 2040}, {"id": 165288}]}]

    def handler(req):
        if req.url.path == "/api/v1/search":
            return httpx.Response(200, json=feed)
        return httpx.Response(200, json={} if req.url.path.endswith("/parse") else [])

    p = Prowlarr("http://p", "k", httpx.MockTransport(handler))
    libs = {MOVIE: Library(MOVIE, "http://r", "k", httpx.MockTransport(handler)),
            SERIES: Library(SERIES, "http://s", "k", httpx.MockTransport(handler))}
    chosen = {"1": {"movie": [165288]}}
    ingest.run(conn, p, libs, [1], chosen, "hu")
    assert db.release(conn, "hu1")["langs"] == ",,"  # not marked: the name decides
    chosen["1"]["native"] = True
    ingest.run(conn, p, libs, [1], chosen, "hu")  # already stored: fixed on the next poll
    assert db.release(conn, "hu1")["langs"] == ",hu,"
    assert ingest.native_lang(feed[0], {"movie": [100037], "native": True}, "hu") is None  # other category
