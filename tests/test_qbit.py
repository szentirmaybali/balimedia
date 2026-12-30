import importlib

import os
import shutil
from urllib.parse import parse_qs

import httpx
import pytest

from app import config, db, movies, qbit
from app.arr import MOVIE
from tests.test_search import IMDB, TOY, prowlarr, rel, tmdb_movies

FILE = b"d4:infod6:lengthi1eee"


class Client:
    """A stand-in for the download client, answering like 5.3 (or like the older 4.x with old=True)."""

    def __init__(self, password="good", old=False):
        self.password, self.old, self.items, self.logins, self.added, self.sid = password, old, [], 0, [], 0
        self.down = False

    def __call__(self, req):
        if self.down:
            raise httpx.ConnectError("refused")
        path = req.url.path
        if path.endswith("/auth/login"):
            self.logins += 1
            if f"password={self.password}" not in req.content.decode():
                return httpx.Response(200, text="Fails.") if self.old else httpx.Response(401, text="Unauthorized")
            self.sid += 1
            return httpx.Response(200 if self.old else 204, text="Ok." if self.old else "",
                                  headers={"set-cookie": f"SID={self.sid}; path=/"})
        if req.headers.get("cookie") != f"SID={self.sid}" or not self.sid:
            return httpx.Response(403)
        if path.endswith("/app/version"):
            return httpx.Response(200, text="v5.3.2")
        if path.endswith("/add"):
            if self.added:
                return httpx.Response(200, text="Fails.") if self.old else httpx.Response(409)
            self.added.append(req.content)
            return httpx.Response(200, text="Ok.")
        if path.endswith("/info"):
            q = req.url.params
            if not q:
                return httpx.Response(200, json=self.items)
            return httpx.Response(200, json=[i for i in self.items if (i["hash"] == q["hashes"] if "hashes" in q else i.get("category", "balimedia") == q["category"])])
        if path.endswith("/delete") and not self.stuck:
            form = parse_qs(req.content.decode())
            assert form["deleteFiles"] == ["true"]
            for i in [i for i in self.items if i["hash"] in form["hashes"][0].split("|")]:
                self.items.remove(i)
                shutil.rmtree(i["content_path"]) if os.path.isdir(i["content_path"]) else os.remove(i["content_path"])
            return httpx.Response(200)
        return httpx.Response(404)

    stuck = False

    def qbit(self, password="good"):
        return qbit.Qbit("http://q:8080", "admin", password, httpx.MockTransport(self))


@pytest.mark.parametrize("old", [False, True])
def test_a_wrong_password_is_tried_once(old):
    server = Client(old=old)
    q = server.qbit("bad")
    for _ in range(3):
        ok, why = q.check()
        assert not ok and "jelszó" in why
    assert server.logins == 1  # more would get our address banned


@pytest.mark.parametrize("old", [False, True])
def test_add_and_log_in_again_when_the_session_ends(old):
    server = Client(old=old)
    q = server.qbit()
    assert q.check() == (True, "qBit 5.3.2")
    server.sid += 1  # the session ran out
    q.add(FILE, 862, "/data/downloads")
    assert server.logins == 2
    sent = server.added[0]
    assert FILE in sent and b"bm-862" in sent and b"/data/downloads" in sent and b"balimedia" in sent
    with pytest.raises(qbit.QbitError, match="már benne van"):
        q.add(FILE, 862, "/data/downloads")


def test_download_states():
    server = Client()
    server.items = [
        {"tags": "bm-1, mine", "state": "downloading", "progress": .436, "dlspeed": 12.3e6, "amount_left": 6.15e9, "added_on": 1},
        {"tags": "bm-2", "state": "stalledUP", "progress": 1, "eta": 8640000, "added_on": 1},
        {"tags": "bm-3", "state": "missingFiles", "progress": .5, "added_on": 1},
        {"tags": "bm-4", "state": "stoppedDL", "progress": .1, "added_on": 1},
        {"tags": "bm-2", "state": "downloading", "progress": 0, "eta": 8640000, "added_on": 2},
        {"tags": "", "state": "downloading"}]
    for n, i in enumerate(server.items):
        i["hash"] = str(n)
    d = server.qbit().downloads()
    assert (d[1]["label"], d[1]["detail"]) == ("letöltés 43%", "12.3 MB/s · még 8 perc")
    assert d[2]["label"] == "letöltés 0%" and not d[2]["done"]  # the newest one counts
    assert d[3]["stuck"] and d[4]["label"] == "szünetel · 10%" and sorted(d) == [1, 2, 3, 4]


def test_a_dead_client_is_not_asked_for_every_card():
    server = Client()
    q = server.qbit()
    q.downloads()
    server.down = True
    with pytest.raises(qbit.QbitError):
        q.downloads(max_age=0)
    q._cache = (0, {})
    server.down = False
    with pytest.raises(qbit.QbitError):  # still resting
        q.downloads()
    assert q.downloads(max_age=0) == {}


def test_fetch_release_never_shows_the_link():
    url = "http://p/2/download?apikey=SECRET&link=x"
    get = lambda answer: qbit.fetch_release(url, httpx.MockTransport(lambda req: answer))
    assert get(httpx.Response(200, content=FILE)) == FILE
    for answer in (httpx.Response(200, text="<html>login</html>"), httpx.Response(500)):
        with pytest.raises(qbit.QbitError) as e:
            get(answer)
        assert "SECRET" not in str(e.value)


def test_best_skips_packs_discs_and_what_nobody_shares():
    def row(name, peers=5, res=1080, tracker="TrackerA"):
        return {"name": name, "peers": peers, "resolution": res, "indexer": tracker}
    ok = lambda r: r["resolution"] >= 1080
    rows = [row("F.2020.Collection.2160p"), row("F.2020.3D.1080p"), row("F.2020.BD50.AVC"), row("F.2020.COMPLETE.BLURAY-X"),
            row("F.2020.1080p.dead", 0), row("F.2020.1080p.unknown", None), row("F.720p", res=720),
            row("A.Complete.Unknown.2024.1080p"), row("F.2020.1080p-B", tracker="TrackerB")]
    assert movies.best(rows, ok)["name"] == "A.Complete.Unknown.2024.1080p"
    assert movies.best(rows, ok, "TrackerB")["name"] == "F.2020.1080p-B"
    assert movies.best(rows[:7], ok) is None


def test_request_and_download_pages(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1, 2], "qbit_password": "good"})
    config.set_raw(main.conn, "known_indexers", {"1": "TrackerA", "2": "TrackerB"})
    main.reconfigure()
    assert main.qbit_client and "good" not in str(config.SECRETS)
    server = Client()
    main.qbit_client, main.libs[MOVIE] = server.qbit(), tmdb_movies()
    main.libs.pop("series")  # its searches would go out to the real TMDB
    monkeypatch.setattr(main, "translate", lambda: None)
    fetched = []
    monkeypatch.setattr(main.qbit, "fetch_release", lambda url: fetched.append(url) or FILE)
    main.prowlarr = prowlarr({
        (1, IMDB): [rel("a", "Toy.Story.1995.1080p.HuN-A", downloadUrl="http://p/a?apikey=SECRET")],
        (2, IMDB): [rel("b", "Toy.Story.1995.2160p.HuN-B", indexer="TrackerB", downloadUrl="http://p/b?apikey=SECRET")]})
    tid = int(c.get("/movie/862").headers["location"].rsplit("/", 1)[1])
    db.trackers(main.conn)

    table = c.get(f"/titles/{tid}/releases").text
    assert table.count("Letöltés</button>") == 2 and "SECRET" not in table
    c.cookies.set("tracker", "TrackerA")  # the best one is on TrackerB, but the user downloads from TrackerA
    assert "Letöltésre vár" in c.post(f"/titles/{tid}/request?view=detail").text
    assert fetched == ["http://p/a?apikey=SECRET"] and len(server.added) == 1
    assert "Toy Story" in c.get("/requests").text  # found by a search, still listed as waiting

    server.items = [{"tags": "bm-862", "state": "downloading", "progress": .5, "dlspeed": 1e6, "eta": 60, "added_on": 1}]
    main.qbit_client._cache = (0, {})
    assert "letöltés 50%" in c.get(f"/titles/{tid}/progress").text and "letöltés 50%" in c.get("/requests").text
    assert "letöltés alatt" in c.get(f"/titles/{tid}/releases").text
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "requested"

    r = c.post(f"/titles/{tid}/grab", data={"guid": "b"})  # the stand-in refuses a second one
    assert "már benne van" in r.text and "HX-Refresh" not in r.headers
    server.down = True
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "requested"  # no answer: nothing is concluded
    server.down, server.items, server.added = False, [], []
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "new"  # removed from the client

    main._links.clear()  # restarted: the link is looked up again
    r = c.post(f"/titles/{tid}/grab", data={"guid": "b"})
    assert "elküldve" in r.text and r.headers["HX-Refresh"] and fetched[-1] == "http://p/b?apikey=SECRET"

    sent = (len(fetched), len(server.added))
    r = c.post(f"/titles/{tid}/grab", data={"guid": "b"})  # a second click on the same one: nothing more happens
    assert "elküldve" in r.text and (len(fetched), len(server.added)) == sent

    db.set_status(main.conn, tid, "new")
    monkeypatch.setattr(main.cfg, "min_resolution", 4320)
    r = c.post(f"/titles/{tid}/request")
    assert "várólista" in r.text and db.get_title(main.conn, tid)["status"] == "waiting"


def test_each_category_downloads_into_its_own_folder(monkeypatch):
    sent = []
    q = qbit.Qbit("http://q", "admin", "x")
    monkeypatch.setattr(q, "_call", lambda method, path, **kw: sent.append(kw["data"]) or httpx.Response(200, text="Ok."))
    q.add(b"x", 5, "/data/downloads/")
    q.add(b"x", 5, "/data/downloads", "series")
    assert [(d["savepath"], d["category"]) for d in sent] == [("/data/downloads/balimedia-film", "balimedia-film"),
                                                             ("/data/downloads/balimedia-sorozat", "balimedia-sorozat")]
