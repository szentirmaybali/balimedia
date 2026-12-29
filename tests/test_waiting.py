import importlib
import time

import pytest

from app import config, db, movies
from app.arr import MOVIE
from tests.test_qbit import FILE, Client
from tests.test_search import IMDB, prowlarr, rel, tmdb_movies


@pytest.mark.parametrize("name,camera", [
    ("F.2026.1080p.TS.HUN-X", True), ("F.2026.HDCAM.1080p-X", True), ("F.2026.1080p.HDTS.x264-X", True), ("F 2026 CAMRip-X", True),
    ("Cam.2018.1080p.WEB-X", False), ("F.2026.1080p.BluRay.DTS-X", False), ("F.2026.1080p.WEB-DL.HUN-TSX", False)])
def test_cinema_recordings(name, camera):
    assert movies.is_camera(name) == camera
    row = {"name": name, "peers": 5, "resolution": 1080, "indexer": "TrackerA"}
    assert (movies.best([row], lambda r: True) is None) == camera


def test_a_waiting_movie_that_got_on_the_disk_is_there():
    conn = db.connect(":memory:")
    ids = [db.upsert_title(conn, MOVIE, {"tmdbId": n, "title": "F"}, in_library=False) for n in (1, 2)]
    for i in ids:
        db.wait_for(conn, i, "", 1.0)
    db.sync_media(conn, {1: 1080}, lambda p: False)
    assert [db.get_title(conn, i)["status"] for i in ids] == ["have", "waiting"]


@pytest.fixture
def site(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "own", "prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1, 2], "qbit_password": "good"})
    config.set_raw(main.conn, "known_indexers", {"1": "TrackerA", "2": "TrackerB"})
    main.reconfigure()
    main.server, main.asked, main.answers = Client(), [], {}
    main.qbit_client, main.libs[MOVIE] = main.server.qbit(), tmdb_movies()
    main.libs.pop("series")  # its searches would go out to the real TMDB
    main.prowlarr = prowlarr(main.answers, main.asked)
    monkeypatch.setattr(main, "translate", lambda: None)
    monkeypatch.setattr(main.qbit, "fetch_release", lambda url: FILE)
    main.tid = int(c.get("/movie/862").headers["location"].rsplit("/", 1)[1])
    main.row = lambda: db.get_title(main.conn, main.tid)
    return main, c


def url(guid):
    return {"downloadUrl": f"http://p/{guid}"}


def test_waits_then_downloads_by_itself(site):
    main, c = site
    main.answers[1, IMDB] = [rel("ts", "Toy.Story.1995.1080p.TS.HuN-X", **url("ts")), rel("lo", "Toy.Story.1995.720p.HuN-X", **url("lo"))]
    page = c.post(f"/titles/{main.tid}/request?view=detail").text
    assert "Várólistán" in page and "bármelyik tracker" in page and "letöltés: be" in page and main.row()["status"] == "waiting"
    for path in ("/requests", "/"):
        assert "várólista" in c.get(path).text
    assert "várólistán" in c.get("/search", params={"q": "Toy Story"}).text and "várólistán" in c.get(f"/title/{main.tid}").text

    main.asked.clear()
    assert main.check_waiting() == 0 and main.asked == []  # searched just now
    new = rel("a", "Toy.Story.1995.1080p.HuN-A", **url("a"))
    main.answers[1, IMDB].append(new)
    db.add_release(main.conn, new, main.tid)  # the poll saw it among the newest
    assert main.check_waiting() == 1 and len(main.server.added) == 1
    assert main.row()["status"] == "requested" and main.asked
    assert main.check_waiting() == 0


def test_old_ones_are_searched_again_and_failures_sooner(site):
    main, c = site
    c.post(f"/titles/{main.tid}/request")
    main.conn.execute("UPDATE titles SET wait_checked = ?", (time.time() - 7 * 3600,))
    main.asked.clear()
    assert main.check_waiting() == 0 and main.asked and time.time() - main.row()["wait_checked"] < 60
    main.answers[2, IMDB] = 500
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    main.check_waiting()
    assert 4.9 * 3600 < time.time() - main.row()["wait_checked"] < 5.1 * 3600
    # it is there, but the client is down: stays on the list and says why
    main.answers[2, IMDB] = [rel("b", "Toy.Story.1995.1080p.HuN-B", indexer="TrackerB", **url("b"))]
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    main.server.down = True
    assert main.check_waiting() == 0 and main.row()["status"] == "waiting" and main.row()["wait_note"]
    assert "nem indult el" in c.get(f"/title/{main.tid}").text


def test_only_tell_and_only_that_tracker(site):
    main, c = site
    c.cookies.set("tracker", "TrackerA")
    db.add_release(main.conn, rel("z", "Other.2020.1080p"), None)  # the tabs know the trackers from the releases
    main.answers[2, IMDB] = [rel("b", "Toy.Story.1995.1080p.HuN-B", indexer="TrackerB", **url("b"))]
    assert "csak innen: TrackerA" in c.post(f"/titles/{main.tid}/request?view=detail").text
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    assert main.check_waiting() == 0 and main.row()["wait_found"] is None  # TrackerB has it, that does not count

    assert "letöltés: ki" in c.post(f"/titles/{main.tid}/wait", data={"auto": 0}).text
    main.answers[1, IMDB] = [rel("a", "Toy.Story.1995.1080p.HuN-A", **url("a"))]
    assert main.check_waiting() == 0 and main.server.added == []
    page = c.get(f"/title/{main.tid}").text
    assert "megjelent:" in page and "HuN-A" in page and "(01)" in page
    assert "letöltés: be" in c.post(f"/titles/{main.tid}/wait", data={"auto": 1}).text
    assert main.check_waiting() == 1 and main.row()["status"] == "requested"


def test_taken_off_during_the_search(site, monkeypatch):
    main, c = site
    c.post(f"/titles/{main.tid}/request")
    main.answers[1, IMDB] = [rel("a", "Toy.Story.1995.1080p.HuN-A", **url("a"))]
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    search = main.search_trackers
    monkeypatch.setattr(main, "search_trackers", lambda t, fresh=False: (search(t, fresh), c.post(f"/titles/{main.tid}/new"))[0])
    assert main.check_waiting() == 0 and main.server.added == [] and main.row()["status"] == "new"


def test_media_page(site):
    main, c = site
    page = c.get("/media").text
    assert 'href="/media" class="on"' in page and "ehhez egy lejátszó kell" in page
    main._collection = [{"kind": "movie", "ext_id": 862, "title": f"Film {n}", "year": 1995, "added": "2026-12-29", "res": 1080,
                         "poster": None, "trackers": []} for n in range(8)]
    page = c.get("/media").text
    assert page.count("card lib") == 8 and "card lib more" not in page
    assert c.get("/movies").text.count("card lib more") == 3
