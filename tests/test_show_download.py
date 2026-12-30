import hashlib
import os
from urllib.parse import parse_qs

import httpx
import pytest

from app import db, importer, qbit, shows
from app.arr import SERIES
from tests.test_show_page import IMDB, app_with, rel


def enc(v) -> bytes:
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, (bytes, str)):
        v = v.encode() if isinstance(v, str) else v
        return b"%d:%s" % (len(v), v)
    if isinstance(v, list):
        return b"l" + b"".join(map(enc, v)) + b"e"
    return b"d" + b"".join(enc(k) + enc(x) for k, x in sorted(v.items())) + b"e"


def release_file(name, *paths):
    info = {"name": name, "piece length": 16384, "pieces": b"x" * 20}
    info |= {"files": [{"length": 5, "path": p.split("/")} for p in paths]} if paths else {"length": 5}
    return enc({"announce": "http://tracker.example/a", "info": info}), hashlib.sha1(enc(info)).hexdigest()


class Client:
    """A download client that remembers what it was told."""

    def __init__(self):
        self.items, self.fail, self.done, self.folder = {}, "", {}, "/data/downloads"

    def __call__(self, req):
        path, q = req.url.path.rsplit("/", 1)[-1], req.url.params
        form = {k: v[0] for k, v in parse_qs(req.content.decode("latin-1")).items()} if req.method == "POST" and path != "add" else {}
        if path == "login":
            return httpx.Response(204)
        if self.fail == path:
            return httpx.Response(500)
        if path == "add":
            body = req.content
            field = lambda n: body.split(b'name="%s"\r\n\r\n' % n.encode())[1].split(b"\r\n")[0].decode() if b'name="%s"' % n.encode() in body else ""
            file = body[body.index(b"d8:announce"):body.rindex(b"\r\n--")]
            h, paths = qbit.contents(file)
            if h in self.items:
                return httpx.Response(409)
            self.items[h] = {"hash": h, "name": paths[0], "category": field("category"), "tags": field("tags"), "progress": .5, "added_on": len(self.items), "save_path": self.folder,
                             "state": "stoppedDL" if field("stopped") else "downloading", "files": {p: 1 for p in paths}}
            return httpx.Response(200, text="Ok.")
        if path == "info" and not q:
            return httpx.Response(200, json=[dict(i, content_path=i["save_path"] if len(i["files"]) > 1 else f"{i['save_path']}/{next(iter(i['files']))}") for i in self.items.values()])
        if path == "info":
            return httpx.Response(200, json=[i for i in self.items.values() if (i["hash"] == q["hashes"] if "hashes" in q else i["category"] == q["category"])])
        if path == "files":
            return httpx.Response(200, json=[{"index": n, "name": p, "priority": on, "progress": self.done.get(p, 0)} for n, (p, on) in enumerate(self.items[q["hash"]]["files"].items())])
        if path == "filePrio":
            files = self.items[form["hash"]]["files"]
            for n in form["id"].split("|"):
                files[list(files)[int(n)]] = int(form["priority"])
            return httpx.Response(200)
        if path == "start":
            self.items[form["hashes"]]["state"] = "downloading"
            return httpx.Response(200)
        if path == "delete":
            for h in form["hashes"].split("|"):
                i = self.items.pop(h)
                for f in i["files"] if form["deleteFiles"] == "true" else ():
                    if os.path.exists(f"{i['save_path']}/{f}"):
                        os.remove(f"{i['save_path']}/{f}")
            return httpx.Response(200)
        return httpx.Response(404)

    def qbit(self):
        return qbit.Qbit("http://q", "admin", "x", httpx.MockTransport(self))

    def on(self):
        return {i["name"]: sorted(p.rsplit("/", 1)[-1] for p, on in i["files"].items() if on) for i in self.items.values()}


def test_contents():
    file, h = release_file("Pack", "S01/a.s01e01.mkv", "S01/a.s01e02.mkv")
    assert qbit.contents(file) == (h, ["S01/a.s01e01.mkv", "S01/a.s01e02.mkv"])
    assert qbit.contents(release_file("One.mkv")[0])[1] == ["One.mkv"]
    for bad in (b"", b"d4:infod6:lengthi1eee", b"d4:info", b"d4:info99:x", b"le"):
        with pytest.raises(qbit.QbitError):
            qbit.contents(bad)


def test_file_codes():
    for name, want in (("d/x-files.s01e02-e03.avi", ["S01E02", "S01E03"]), ("Oz 1x02 - Title.mkv", ["S01E02"]), ("Show.S04/bonus.mkv", []),
                       ("Film.1920x1080.mkv", []), ("S04.pack/Show.S04.mkv", [])):
        assert shows.file_codes(name) == want
    assert [shows.span(c) for c in (["S04E01"], ["S04E01", "S04E02"], ["S04E01", "S04E03"], ["S01E01", "S02E01"], [])] == \
        ["S04E01", "S04E01–E02", "S04 · 2 rész", "S01–S02 · 2 rész", "teljes kiadás"]


def test_the_same_videos_as_the_import():
    assert set(shows.VIDEO) == importer.VIDEO and "S01/a.s01e01.m2ts".endswith(shows.VIDEO)


def test_plan():
    row = lambda episodes, res=1080, peers=5, name="x", tracker="TrackerA": {"episodes": episodes, "resolution": res, "peers": peers, "name": name, "indexer": tracker}
    fits = lambda r: r["resolution"] >= 1080
    pack, big, one, two = row("S04"), row("S01,S02,S03,S04"), row("S04E01"), row("S04E02,S04E03")
    rels = [big, pack, one, two, row("S04E04", 720), row("S04E04", peers=0)]
    want = ["S04E01", "S04E02", "S04E03", "S04E04"]
    assert shows.packs_of(rels, 4, fits) == [pack, big]  # of the same sharpness the one with fewer other seasons
    assert shows.plan(4, want, True, rels, fits) == ([], want)  # nothing there yet: the pack
    picks, left = shows.plan(4, want, False, rels, fits)
    assert [p[0] for p in picks] == [one, two] and left == ["S04E04"]  # some there: single ones, the rest out of the pack
    assert shows.plan(4, want, True, [one], fits)[1] == want[1:]
    assert shows.plan(4, want[:1], False, rels, fits, "TrackerB") == ([], want[:1])


def test_only_the_wanted_files(monkeypatch):
    monkeypatch.setattr(qbit.time, "sleep", lambda s: None)
    server = Client()
    q = server.qbit()
    file, h = release_file("Pack", "a.s01e01.mkv", "a.s01e02.mkv", "a.s01e03.mkv", "a.nfo")
    want = lambda *codes: lambda path: set(shows.file_codes(path)) & set(codes)
    q.add_part(file, 7, "/data/downloads", want("S01E02"))
    assert server.on() == {"a.s01e01.mkv": ["a.s01e02.mkv"]} and server.items[h]["state"] == "downloading"
    assert (server.items[h]["category"], server.items[h]["tags"]) == ("balimedia-sorozat", "bm-tv-7")
    q.add_part(file, 7, "/data/downloads", want("S01E03"))  # another one of the same pack: the first stays
    assert server.on() == {"a.s01e01.mkv": ["a.s01e02.mkv", "a.s01e03.mkv"]}
    assert list(q.shows(0)) == [h] and q.items(0) == [] and q.downloads(0) == {}  # not taken for the movie with the same number

    server.items[h]["category"] = "mine"  # the user's own download
    with pytest.raises(qbit.AlreadyThere):
        q.add_part(file, 7, "/data/downloads", want("S01E01"))
    server.items.clear()
    server.fail = "filePrio"
    with pytest.raises(qbit.QbitError):
        q.add_part(file, 7, "/data/downloads", want("S01E01"))
    assert server.items == {}  # not left there to fetch everything


PACK = "Tulsa.King.S04.1080p.HUN-P"
BIG = "Tulsa.King.S03-S04.1080p.HUN-Q"
FILES = {PACK: [f"Tulsa.King.S04E0{n}.1080p.mkv" for n in (1, 2, 3)] + ["info.nfo"], "Tulsa.King.S04E01.1080p.HUN-X": [],
         BIG: [f"S0{s}/Tulsa.King.S0{s}E0{n}.mkv" for s in (3, 4) for n in (1, 2)], "Tulsa.King.S04.1080p.HUN-RAR": ["a.rar", "a.r00"]}


def with_client(monkeypatch, tmp_path, *names, peers=5):
    found = [dict(rel(n), downloadUrl=f"http://p/{n}", seeders=peers) for n in names]
    main, c = app_with(monkeypatch, tmp_path, {(1, IMDB): found}, [])
    server = Client()
    main.qbit_client = server.qbit()
    main.templates.env.globals["can_download"] = True
    monkeypatch.setattr(main.qbit, "fetch_release", lambda url: release_file(url.rsplit("/", 1)[-1] + ("" if FILES[url.rsplit("/", 1)[-1]] else ".mkv"), *FILES[url.rsplit("/", 1)[-1]])[0])
    return main, c, server, int(c.get("/show/153312").headers["location"].rsplit("/", 1)[1])


def test_download_an_untouched_season(monkeypatch, tmp_path):
    main, c, server, tid = with_client(monkeypatch, tmp_path, "Tulsa.King.S04E01.1080p.HUN-X", BIG, PACK)
    page = c.get(f"/titles/{tid}/show/4").text
    assert "Évad letöltése · 1080p · 3.0 GB" in page and page.count(">Letöltés</button>") >= 3 and "még nem ment le" in page
    r = c.post(f"/titles/{tid}/show/4")
    assert "3 rész" in r.text and r.headers["HX-Trigger"] == "grabbed" and "letöltőben" in r.text
    assert server.on() == {FILES[PACK][0]: sorted(FILES[PACK])}  # all of the pack, nothing else
    row = db.get_title(main.conn, tid)
    assert row["status"] == "requested" and row["followed"]
    assert "Nincs most letölthető" in c.post(f"/titles/{tid}/show/4").text and len(server.items) == 1  # not twice
    page = c.get(f"/titles/{tid}/actions").text
    assert "S04E01–E03" in page and "letöltés 50%" in page and "every 5s" in page
    assert "Tulsa King" in c.get("/requests").text and "letöltés · 1" in c.get("/requests").text

    server.items[next(iter(server.items))]["state"] = "stalledUP"
    main.qbit_client._cache = (0, [])
    assert "mappába rakás" in c.get(f"/titles/{tid}/actions").text
    server.fail = "info"
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "requested"  # not answering is not the same as gone
    server.fail = ""
    main.qbit_client._down = (0, "")
    server.items.clear()
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "new" and db.grabs_of(main.conn, tid) == []


def test_missing_episodes_singles_first_then_out_of_the_pack(monkeypatch, tmp_path):
    main, c, server, tid = with_client(monkeypatch, tmp_path, "Tulsa.King.S04E01.1080p.HUN-X", PACK)
    monkeypatch.setattr(main, "on_disk_item", lambda n, kind="movie": {"eps": {"S04E02": 1080}} if kind == SERIES else None)
    assert "Hiányzók letöltése · 2 rész" in c.get(f"/titles/{tid}/show/4").text
    assert "2 rész" in c.post(f"/titles/{tid}/show/4").text
    assert server.on() == {"Tulsa.King.S04E01.1080p.HUN-X.mkv": ["Tulsa.King.S04E01.1080p.HUN-X.mkv"], FILES[PACK][0]: ["Tulsa.King.S04E03.1080p.mkv"]}


def test_one_episode_and_one_season_out_of_a_big_pack(monkeypatch, tmp_path):
    main, c, server, tid = with_client(monkeypatch, tmp_path, BIG)
    c.get(f"/titles/{tid}/show/4")
    assert "S04E02" in c.post(f"/titles/{tid}/show/4", data={"ep": 2}).text
    assert list(server.on().values()) == [["Tulsa.King.S04E02.mkv"]]
    server.items.clear()
    main.sync_downloads()
    assert "ezt az évadot" in c.get(f"/titles/{tid}/show/3").text
    c.post(f"/titles/{tid}/grab", data={"guid": BIG + "TrackerA", "season": "3"})
    assert list(server.on().values()) == [["Tulsa.King.S03E01.mkv", "Tulsa.King.S03E02.mkv"]]
    c.post(f"/titles/{tid}/show/4")  # the other season of the same pack is switched on beside it
    assert len(server.items) == 1 and len(next(iter(server.on().values()))) == 4
    assert db.grabs_of(main.conn, tid)[0]["codes"] == ["S03E01", "S03E02", "S04E01", "S04E02"]


def test_an_archived_pack_is_not_guessed_at(monkeypatch, tmp_path):
    main, c, server, tid = with_client(monkeypatch, tmp_path, "Tulsa.King.S04.1080p.HUN-RAR")
    c.get(f"/titles/{tid}/show/4")
    assert "nem látszanak külön" in c.post(f"/titles/{tid}/show/4", data={"ep": 1}).text and server.items == {}
    assert db.get_title(main.conn, tid)["status"] == "new"
    assert "nem látszanak külön" in c.post(f"/titles/{tid}/show/4").text and server.items == {}
    c.post(f"/titles/{tid}/grab", data={"guid": "Tulsa.King.S04.1080p.HUN-RARTrackerA", "season": "4"})  # by hand it can be sent
    assert len(server.items) == 1


def test_nobody_shares_it(monkeypatch, tmp_path):
    main, c, server, tid = with_client(monkeypatch, tmp_path, PACK, peers=0)
    c.get(f"/titles/{tid}/show/4")
    assert "nincs rá alkalmas kiadás" in c.post(f"/titles/{tid}/show/4").text and server.items == {}
