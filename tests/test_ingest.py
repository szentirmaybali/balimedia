import httpx

from app import db, ingest
from app.arr import MOVIE, SERIES, Prowlarr, ep_codes, imdb_of, kind_of, resolution_of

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


class Lookup:
    """Stands in for movies.TmdbMovies / shows.TmdbShows: knows the titles in `hits`."""
    def __init__(self, hits, calls):
        self.hits, self.calls = hits, calls

    def wants(self, name):
        return True

    def parse_title(self, name):
        return "Futball"

    def lookup(self, term):
        return self.get(term)

    def get(self, term):
        self.calls.append(("GET", "/lookup", term))
        return self.hits.get(term, [])


def make_clients(calls=None):
    calls = calls if calls is not None else []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        return httpx.Response(200, json=RELEASES.get(int(req.url.params["indexerIds"]), []))

    return Prowlarr("http://p", "k", httpx.MockTransport(handler)), {
        MOVIE: Lookup({"imdb:tt0999913": [MOVIE_HIT]}, calls), SERIES: Lookup({"imdb:tt15399640": [SERIES_HIT]}, calls)}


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

    p = Prowlarr("http://p", "k", httpx.MockTransport(lambda req: httpx.Response(200, json=feed)))
    libs = {MOVIE: Lookup({}, []), SERIES: Lookup({}, [])}
    chosen = {"1": {"movie": [165288]}}
    ingest.run(conn, p, libs, [1], chosen, "hu")
    assert db.release(conn, "hu1")["langs"] == ",,"  # not marked: the name decides
    chosen["1"]["native"] = True
    ingest.run(conn, p, libs, [1], chosen, "hu")  # already stored: fixed on the next poll
    assert db.release(conn, "hu1")["langs"] == ",hu,"
    assert ingest.native_lang(feed[0], {"movie": [100037], "native": True}, "hu") is None  # other category


def test_nobody_waits_for_the_trackers():
    """The lock of the database is free while Prowlarr or a lookup is being waited for."""
    import threading
    lock, held = threading.Lock(), []
    prowlarr, libs = make_clients()
    for client in (prowlarr, *libs.values()):
        client.get = lambda *a, real=client.get, **kw: held.append(lock.locked()) or real(*a, **kw)
    stats = ingest.run(db.connect(":memory:"), prowlarr, libs, [1, 2], lock=lock)
    assert stats["new"] == 4 and len(held) > 4 and not any(held) and not lock.locked()


def test_a_release_a_search_has_stored_meanwhile_gets_on_the_list():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    real, straw = libs[MOVIE].lookup, RELEASES[1][0]

    def lookup(term):  # the user opens the movie's page during the poll
        found = real(term)
        if not db.has_release(conn, "g1"):
            db.add_found(conn, straw, db.upsert_title(conn, MOVIE, MOVIE_HIT, False))
        return found
    libs[MOVIE].lookup = lookup
    ingest.run(conn, prowlarr, libs, [1])
    assert conn.execute("SELECT feed FROM releases WHERE guid = 'g1'").fetchone()[0] == 1


def test_tracker_filter():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    ingest.run(conn, prowlarr, libs, [1])
    assert db.trackers(conn) == ["TrackerB"]
    assert len(db.query_titles(conn, 0, tracker="TrackerB")) == 2
    assert db.query_titles(conn, 0, tracker="TrackerA") == []


def test_ep_codes():
    assert ep_codes("Yellowjackets.S04E05.1080p") == ["S04E05"]
    assert ep_codes("Show.S01E01-E03.1080p") == ["S01E01", "S01E02", "S01E03"]
    assert ep_codes("Lawmen.S01.1080p") == ["S01"]
    assert ep_codes("Eureka.S01-S03.COMPLETE") == ["S01", "S02", "S03"]
    assert ep_codes("Movie.2026.1080p") == []
    for name in ("Show.S01E01-1080p.WEB-X", "Show.S01E01-720p", "Show.S01E01-10bit.1080p", "Show.S01E01.1080p", "Show.S01E01-X264"):
        assert ep_codes(name) == ["S01E01"]
    assert ep_codes("Show.S01E01-03.1080p") == ep_codes("Show.S01E01E02E03-X") == ep_codes("Show.S01E01-E02-E03") == ["S01E01", "S01E02", "S01E03"]
