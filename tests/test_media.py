import importlib
from types import SimpleNamespace

import httpx

from app import config, db, media, qbit
from app.jellyfin import Jellyfin
from tests.test_importer import disk, make  # noqa: F401
from tests.test_qbit import FILE, Client
from tests.test_search import IMDB, prowlarr, rel, tmdb_movies


def source(path, width=1920, height=800, size=7e9, codec="h264"):
    return {"Path": path, "Size": int(size), "MediaStreams": [
        {"Type": "Video", "Codec": codec, "Width": width, "Height": height, "VideoRangeType": "SDR"},
        {"Type": "Audio", "Codec": "eac3", "Language": "hun", "ChannelLayout": "5.1"},
        {"Type": "Audio", "Codec": "eac3", "Language": "eng", "ChannelLayout": "5.1"},
        {"Type": "Subtitle", "Language": "hun"}, {"Type": "Subtitle", "Language": "hun"}, {"Type": "Subtitle", "Language": "eng"}]}


def item(tmdb, name, *sources, id="abc1", date="2026-12-29T09:38:49Z"):
    return {"Id": id, "Name": name, "ProductionYear": 1995, "DateCreated": date, "ImageTags": {"Primary": "x"},
            "ProviderIds": {"Tmdb": str(tmdb)} if tmdb else {}, "MediaSources": list(sources)}


def test_collection_reads_versions_best_first():
    got = media.collection([
        item(862, "Játékháború", source("/m/a - 1080p.mkv"), source("/m/a - 2160p.mkv", 3840, 1600, 2e10, "hevc")),
        item(None, "Házi videó", source("/m/h.mkv", 640, 480), id="abc2", date="2026-12-30T00:00:00Z"),
        item(5, "Fájl nélkül", id="abc3")], "jellyfin")
    assert [(i["title"], i["ext_id"], i["res"]) for i in got] == [("Házi videó", None, 480), ("Játékháború", 862, 2160)]
    best, other = got[1]["files"]
    assert (best["quality"], best["video"], best["release"]) == ("2160p", "H.265 · SDR", "a - 2160p.mkv")
    assert (other["audio"], other["subs"], other["res"]) == ("hun E-AC3 5.1, eng E-AC3 5.1", "hun, eng", 1080)


def test_statuses_follow_the_disk():
    conn = db.connect(":memory:")
    ids = {n: db.upsert_title(conn, "movie", {"tmdbId": n, "title": f"F{n}"}, in_library=False) for n in range(1, 7)}
    status = lambda n: db.get_title(conn, ids[n])["status"]
    db.set_status(conn, ids[2], "have"), db.set_status(conn, ids[3], "requested"), db.set_status(conn, ids[4], "hidden")
    for n, h in ((5, "h5"), (6, "h6")):
        db.add_import(conn, ids[n], {"hash": h, "name": "x"}, f"/m/{n}.mkv", 1080, 1, None)
    db.sync_media(conn, {1: 1080, 3: 720, 4: 1080}, lambda p: p == "/m/5.mkv")
    assert [status(n) for n in ids] == ["have", "new", "requested", "hidden", "have", "new"]
    assert db.get_title(conn, ids[1])["file_res"] == 1080
    # 6 was deleted by the user: its download, still shared, must not be linked again by itself
    assert conn.execute("SELECT 1 FROM imports WHERE hash = 'h6'").fetchone() and db.import_error(conn, ids[6]) == ""
    assert db.put_back(conn, ids[6]) and not db.put_back(conn, ids[5])


def test_speed_is_the_growth_of_the_download(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(qbit.time, "monotonic", lambda: now[0])
    server = Client()
    q = server.qbit()

    def after(seconds, done, dlspeed):
        now[0] += seconds
        server.items = [{"tags": "bm-1", "hash": "h", "state": "downloading", "progress": done / 1e9, "completed": done,
                         "amount_left": 1e9 - done, "dlspeed": dlspeed, "added_on": 1}]
        return q.downloads(max_age=0)[1]["detail"]
    assert after(0, 0, 80e6).startswith("80.0 MB/s")  # nothing to compare with yet
    assert after(10, 250e6, 3000) == "25.0 MB/s · még 1 perc"  # the network's number has dropped, the download has not
    after(20, 750e6, 3000)
    after(20, 800e6, 3000)
    assert after(20, 800e6, 3000) == "1.2 MB/s · még 2 perc"  # 50 MB in the last 40 s: old samples no longer count
    assert after(1, 100e6, 5e6).startswith("5.0 MB/s")  # checked again: starts anew
    server.items = []
    q.items(max_age=0)
    assert q._samples == {}


def test_jellyfin_calls():
    def handler(req):
        if req.url.path == "/Items":
            assert "MediaSources" in req.url.params["Fields"]
            return httpx.Response(200, json={"Items": [item(1, "A", source("/a.mkv"))]})
        return httpx.Response(200, content=b"jpg", headers={"content-type": "image/jpeg"})
    j = Jellyfin("http://j", "k", httpx.MockTransport(handler))
    assert len(j.movies()) == 1 and j.poster("abc") == (b"jpg", "image/jpeg")


def test_pages_with_local_media(monkeypatch, tmp_path, disk):  # noqa: F811
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "own", "prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1], "qbit_password": "good",
                            "movie_folder": str(disk / "movies"), "qbit_folder": str(disk / "downloads")})
    main.reconfigure()
    server, asked = Client(), []
    shelf = [item(862, "Játékháború", source("/m/toy - 2160p.mkv", 3840, 1600), source("/m/toy - 1080p.mkv")),
             item(None, "Házi videó", source("/m/h.mkv"), id="abc2")]

    def read():
        asked.append(1)
        if isinstance(shelf, Exception):
            raise shelf
        return shelf
    main.qbit_client, main.libs["movie"] = server.qbit(), tmdb_movies()
    main.libs.pop("series")  # its searches would go out to the real TMDB
    main.players = [SimpleNamespace(name="jellyfin", label="Jellyfin", movies=read, poster=lambda i: (b"jpg", "image/jpeg"), refresh=lambda: None)]
    monkeypatch.setattr(main, "translate", lambda: None)

    home = c.get("/").text
    assert "Saját média" in home and "Játékháború" in home and 'href="/movie/862"' in home and "nem ismerte fel" in home
    c.get("/"), c.get("/movies")
    assert len(asked) == 1  # not asked again for every page
    assert c.get("/media/poster/jellyfin/abc1").content == b"jpg"
    assert c.get("/media/poster/jellyfin/a.b").status_code == 404 and c.get("/media/poster/plex/abc1").status_code == 404
    assert "megvan" in c.get("/search", params={"q": "Toy Story"}).text

    url = c.get("/movie/862").headers["location"]
    tid = int(url.rsplit("/", 1)[1])
    page = c.get(url).text
    assert "2160p" in page and "hun E-AC3 5.1" in page and "további változat" in page and "/m/toy - 1080p.mkv" in page
    assert db.get_title(main.conn, tid)["status"] == "have"
    main.refresh_media()
    assert f'href="{url}"' in c.get("/").text

    kept, shelf = shelf, RuntimeError("down")
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "have" and "Játékháború" in c.get("/").text  # no answer changes nothing
    shelf = []
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "new" and '<section class="mine">' not in c.get("/").text

    # downloaded and put in place, then deleted from the library, then wanted again while it is still shared
    monkeypatch.setattr(main.qbit, "fetch_release", lambda url: FILE)
    main.prowlarr = prowlarr({(1, IMDB): [rel("g", "Toy.Story.1995.1080p.HuN-A", downloadUrl="http://p/a")]})
    d = make(disk / "downloads/Toy.Story.1995.1080p.HuN-A", {"a.mkv": 10})
    c.get(f"/titles/{tid}/releases")  # the search stores the release
    assert "elküldve" in c.post(f"/titles/{tid}/grab", data={"guid": "g"}).text
    server.items = [{"hash": "h", "name": d.name, "content_path": str(d), "tags": "bm-862", "state": "stalledUP", "progress": 1}]
    assert main.import_finished() == 1
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "have"  # Jellyfin has not seen it yet, but the file is there
    film = next((disk / "movies").rglob("*.mkv"))
    film.unlink()
    main.refresh_media()
    assert db.get_title(main.conn, tid)["status"] == "new" and main.import_finished() == 0 and not film.exists()
    assert "elküldve" in c.post(f"/titles/{tid}/grab", data={"guid": "g"}).text
    assert main.import_finished() == 1 and film.exists()
