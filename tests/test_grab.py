import httpx

from app import db, grab, ingest
from app.arr import MOVIE, SERIES, Library
from tests.test_ingest import make_clients


def rel(guid, indexer, weight, approved=True, season=None, eps=(), full=False):
    return {"guid": guid, "indexerId": 1, "indexer": f"{indexer} (Prowlarr)", "releaseWeight": weight,
            "approved": approved, "title": guid, "mappedSeasonNumber": season,
            "mappedEpisodeNumbers": list(eps), "fullSeason": full}


def lib_with(kind, results, posted=None):
    def handler(req):
        if req.method == "POST":
            posted.append(req.content)
            return httpx.Response(200, json={})
        return httpx.Response(200, json=results)
    return Library(kind, "http://x", "k", httpx.MockTransport(handler))


def test_movie_picks_best_approved_from_tracker_only():
    results = [rel("a", "TrackerA", 0), rel("b", "TrackerB", 2, approved=False), rel("c", "TrackerB", 3), rel("d", "TrackerB", 5)]
    picks = grab.best_from_tracker(lib_with(MOVIE, results), 1, "TrackerB", set())
    assert [p["guid"] for p in picks] == ["c"]


def test_movie_nothing_from_tracker():
    assert grab.best_from_tracker(lib_with(MOVIE, [rel("a", "TrackerA", 0)]), 1, "TrackerB", set()) == []


def test_series_pack_wins_and_blocks_overlapping_episodes():
    results = [rel("pack", "TrackerB", 0, season=1, eps=range(1, 11), full=True),
               rel("e1", "TrackerB", 1, season=1, eps=[1]), rel("other", "TrackerB", 2, season=2, eps=[1])]
    picks = grab.best_from_tracker(lib_with(SERIES, results), 1, "TrackerB", {1})
    assert [p["guid"] for p in picks] == ["pack"]


def test_series_episodes_dedup_and_skip_later_pack():
    results = [rel("e1", "TrackerB", 0, season=3, eps=[1]), rel("e1b", "TrackerB", 1, season=3, eps=[1]),
               rel("e2", "TrackerB", 2, season=3, eps=[2]), rel("pack", "TrackerB", 3, season=3, eps=[1, 2, 3], full=True),
               rel("bh", "TrackerA", 4, season=3, eps=[3])]
    picks = grab.best_from_tracker(lib_with(SERIES, results), 1, "TrackerB", {3})
    assert [p["guid"] for p in picks] == ["e1", "e2"]


def test_grab_exact_matches_guid_even_if_not_approved():
    posted = []
    results = [rel("x", "TrackerB", 0), rel("want", "TrackerA", 9, approved=False)]
    got = grab.grab_exact(lib_with(MOVIE, results, posted), 1, {"guid": "want", "name": "Movie.2026.1080p"})
    assert got["guid"] == "want" and b'"want"' in posted[0]


def test_tracker_filter():
    conn = db.connect(":memory:")
    prowlarr, libs = make_clients()
    ingest.run(conn, prowlarr, libs, [1])
    assert db.trackers(conn) == ["TrackerB"]
    assert len(db.query_titles(conn, 0, tracker="TrackerB")) == 2
    assert db.query_titles(conn, 0, tracker="TrackerA") == []


def test_new_episode_picks_only_cover_new():
    results = [rel("e5", "TrackerB", 0, season=4, eps=[5]), rel("e6", "TrackerB", 1, season=4, eps=[6]),
               rel("bh5", "TrackerA", 2, season=4, eps=[5])]
    lib = lib_with(SERIES, results)
    assert [p["guid"] for p in grab.new_episode_picks(lib, 1, "TrackerB", ["S04E05"])] == ["e5"]
    assert [p["guid"] for p in grab.new_episode_picks(lib, 1, "", ["S04E05"])] == ["e5"]


def test_ep_codes():
    from app.arr import ep_codes
    assert ep_codes("Yellowjackets.S04E05.1080p") == ["S04E05"]
    assert ep_codes("Show.S01E01-E03.1080p") == ["S01E01", "S01E02", "S01E03"]
    assert ep_codes("Lawmen.S01.1080p") == ["S01"]
    assert ep_codes("Eureka.S01-S03.COMPLETE") == ["S01", "S02", "S03"]
    assert ep_codes("Movie.2026.1080p") == []


def test_collection_newest_first_only_with_files():
    from app import library

    def handler(req):
        p = req.url.path
        if p == "/api/v3/movie":
            return httpx.Response(200, json=[
                {"id": 1, "tmdbId": 1, "title": "Old", "hasFile": True, "titleSlug": "1", "images": [],
                 "movieFile": {"dateAdded": "2026-01-01T00:00:00Z", "quality": {"quality": {"resolution": 1080}}}},
                {"id": 2, "tmdbId": 2, "title": "NoFile", "hasFile": False, "images": []},
                {"id": 3, "tmdbId": 3, "title": "New", "hasFile": True, "titleSlug": "3",
                 "images": [{"coverType": "poster", "remoteUrl": "http://p/3.jpg"}],
                 "movieFile": {"dateAdded": "2026-12-01T00:00:00Z", "quality": {"quality": {"resolution": 2160}}}}])
        if p == "/api/v3/series":
            return httpx.Response(200, json=[
                {"id": 9, "tvdbId": 9, "title": "Show", "titleSlug": "show", "images": [],
                 "statistics": {"episodeFileCount": 2, "episodeCount": 10}},
                {"id": 8, "tvdbId": 8, "title": "Empty", "images": [], "statistics": {"episodeFileCount": 0}}])
        if p == "/api/v3/history":
            return httpx.Response(200, json={"totalRecords": 3, "records": [
                {"movieId": None, "seriesId": 9, "sourceTitle": "Show.S01E02", "date": "2", "data": {"indexer": "TrackerB (Prowlarr)"}},
                {"movieId": None, "seriesId": 9, "sourceTitle": "Show.S01E01", "date": "1", "data": {"indexer": "TrackerA (Prowlarr)"}},
                {"movieId": 3, "sourceTitle": "New.2160p", "date": "3", "data": {"indexer": "TrackerA (Prowlarr)"}}]})
        if p == "/api/v3/episodefile":
            return httpx.Response(200, json=[{"dateAdded": "2026-06-01T00:00:00Z", "sceneName": "Show.S01E02", "quality": {"quality": {"resolution": 720}}},
                                             {"dateAdded": "2026-12-10T00:00:00Z", "quality": {"quality": {"resolution": 1080}}}])
        return httpx.Response(404)

    t = httpx.MockTransport(handler)
    libs = {MOVIE: Library(MOVIE, "http://r", "k", t), SERIES: Library(SERIES, "http://s", "k", t)}
    items = library.collection(libs)
    assert [i["title"] for i in items] == ["Show", "New", "Old"]
    show = items[0]
    assert show["res"] == 1080 and show["eps_have"] == 2 and items[1]["poster"] == "http://p/3.jpg"
    assert show["trackers"] == ["TrackerB"]  # only S01E02's file is on disk, and it came from TrackerB
    assert items[2]["trackers"] == []      # "Old" was never grabbed
    assert items[1]["trackers"] == ["TrackerA"]  # no scene name on the file → every grab of it
