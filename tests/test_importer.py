import importlib
import os

import pytest

from app import config, db, importer, movies
from app.importer import ImportProblem
from tests.test_qbit import Client
from tests.test_search import TOY


def make(root, files):
    for name, size in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode().ljust(size, b"."))
    return root


@pytest.fixture
def disk(tmp_path):
    (tmp_path / "downloads").mkdir()
    (tmp_path / "movies").mkdir()
    return tmp_path


def place(disk, content, title="Toy Story", year=1995, res=1080):
    return importer.place(str(content), str(disk / "movies"), title, year, res)


def tree(disk):
    return sorted(str(p.relative_to(disk / "movies")) for p in (disk / "movies").rglob("*") if p.is_file())


def test_links_the_movie_and_its_subtitles(disk):
    d = make(disk / "downloads/Toy.Story-X", {"toy.mkv": 9000, "toy.nfo": 5, "Sample/toy-sample.mkv": 8000, "toy.trailer.mkv": 8000,
                                              "toy.hun.srt": 5, "Subs/toy.hun.forced.srt": 5, "Subs/English.srt": 5, "Extras/making.mkv": 8900})
    path = place(disk, d)
    assert path == str(disk / "movies/Toy Story (1995)/Toy Story (1995) - 1080p.mkv")
    assert os.path.samefile(path, d / "toy.mkv")  # one file under two names, the original stays
    assert tree(disk) == [f"Toy Story (1995)/Toy Story (1995) - 1080p{e}" for e in (".en.srt", ".hu.forced.srt", ".hu.srt", ".mkv")]
    assert place(disk, d) == path and len(tree(disk)) == 4  # again: nothing new


def test_a_better_or_equal_version_goes_next_to_the_old_one(disk):
    a, b, c = (make(disk / f"downloads/{n}", {f"{n}.mkv": 900}) for n in "abc")
    first = place(disk, a)
    before = open(first, "rb").read()
    place(disk, b, res=2160), place(disk, c)
    assert tree(disk) == [f"Toy Story (1995)/Toy Story (1995) - {n}.mkv" for n in ("1080p v2", "1080p", "2160p")]
    assert open(first, "rb").read() == before


def test_a_single_file_download_and_an_odd_title(disk):
    f = make(disk / "downloads", {"Sample.2020.mp4": 900}) / "Sample.2020.mp4"  # the movie itself may be called that
    assert place(disk, f, 'Mission: Impossible / "Fallout"?', None, 0).endswith("/Mission - Impossible Fallout/Mission - Impossible Fallout.mp4")
    d = make(disk / "downloads/Trailer.Park.2020", {"Trailer.Park.2020.mkv": 900, "sample.mkv": 9})
    assert os.path.samefile(place(disk, d, "Trailer Park", 2020), d / "Trailer.Park.2020.mkv")
    assert importer.safe_name("../../etc") == "etc" and importer.safe_name("???") == ""


@pytest.mark.parametrize("files,why", [
    ({"a.rar": 900, "a.r00": 900}, "tömörített"),
    ({"one.mkv": 900, "two.mkv": 800}, "több film"),
    ({"film.cd1.avi": 700, "film.cd2.avi": 700}, "több film"),
    ({"BDMV/STREAM/00001.m2ts": 900}, "lemezmásolat"),
    ({"film.iso": 900}, "lemezmásolat"),
    ({"readme.txt": 5}, "nincs benne videófájl")])
def test_unclear_downloads_are_not_guessed(disk, files, why):
    with pytest.raises(ImportProblem, match=why):
        place(disk, make(disk / "downloads/x", files))
    assert tree(disk) == []


def test_missing_folders_and_other_disks_are_told(disk, monkeypatch):
    with pytest.raises(ImportProblem, match="nem látja a letöltött"):
        place(disk, disk / "downloads/none")
    d = make(disk / "downloads/x", {"x.mkv": 9})
    with pytest.raises(ImportProblem, match="filmek mappáját"):
        importer.place(str(d), str(disk / "nowhere"), "X", 2020, 0)

    def other_disk(*a):
        raise OSError(18, "Invalid cross-device link")
    monkeypatch.setattr(os, "link", other_disk)
    with pytest.raises(ImportProblem, match="nem egy lemezen"):
        place(disk, d)
    assert importer.check(str(disk / "downloads"), str(disk / "movies"))[0]
    assert not importer.check(str(disk / "downloads"), str(disk / "nowhere"))[0]


def test_a_link_inside_the_download_is_not_followed(disk):
    make(disk, {"secret.mkv": 9999})
    d = make(disk / "downloads/x", {"x.mkv": 9})
    (d / "big.mkv").symlink_to(disk / "secret.mkv")
    assert os.path.samefile(place(disk, d), d / "x.mkv")


def test_finished_downloads_are_imported(monkeypatch, tmp_path, disk):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1], "qbit_password": "good",
                            "movie_folder": str(disk / "movies"), "qbit_folder": str(disk / "downloads")})
    main.reconfigure()
    server, told = Client(), []
    main.qbit_client = server.qbit()
    main.players = [type("J", (), {"refresh": lambda self: told.append(1)})()]
    tid = db.upsert_title(main.conn, "movie", movies.as_lookup(TOY), in_library=False)
    db.add_release(main.conn, {"guid": "g", "indexer": "TrackerA", "title": "Toy.Story.1995.1080p.HuN-A HUN"}, tid)
    db.set_sent(main.conn, tid, "g")
    d = make(disk / "downloads/Toy.Story.1995.1080p.HuN-A", {"a.rar": 10})
    item = {"hash": "h1", "name": d.name, "content_path": str(d), "tags": "bm-862", "state": "downloading", "progress": .9, "added_on": 1}
    server.items = [item]
    assert main.import_finished() == 0 and main.import_error(tid) == ""  # still downloading
    item.update(state="stalledUP", progress=1)
    assert main.import_finished() == 0
    page = c.get(f"/titles/{tid}/progress").text
    assert "tömörített" in page and "Újra" in page and "every 5s" not in page

    (d / "a.rar").unlink(), make(d, {"a.mkv": 10})
    assert main.import_finished() == 0  # it waits for the user
    assert c.post(f"/titles/{tid}/import").headers["HX-Refresh"]
    want = disk / "movies/Toy Story (1995)/Toy Story (1995) - 1080p.mkv"
    assert want.exists() and told == [1]
    t = db.query_titles(main.conn, 0, title_id=tid)[0]
    assert (t["status"], t["file_res"]) == ("have", 1080)
    db.add_release(main.conn, {"guid": "g2", "indexer": "TrackerB", "title": "Toy.Story.1995.1080p.HuN-A HUN"}, tid)
    db.add_release(main.conn, {"guid": "g3", "indexer": "TrackerB", "title": "Toy.Story.1995.720p.HuN-B"}, tid)
    states = lambda: {r["guid"]: r["state"] for r in main.release_rows(db.query_titles(main.conn, 0, title_id=tid)[0])}
    assert states() == {"g": "have", "g2": "get", "g3": "get"}  # only the one that was downloaded
    page = c.get(f"/title/{tid}").text
    assert str(want) in page and "Jobb minőség keresése" not in page
    assert main.import_finished() == 0 and len(told) == 1

    server.items = []  # removed from the client: the movie stays ours
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "have"
    db.set_sent(main.conn, tid, "g3")  # another one was asked for, then removed
    assert states() == {"g": "have", "g2": "get", "g3": "queued"}
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "have" and states() == {"g": "have", "g2": "get", "g3": "get"}


def test_state_of_a_release():
    r = {"name": "Film.2020.1080p.HuN-X HUN", "sent": 0}
    state = lambda files, **kw: movies.state_of(dict(r, **kw), kw.pop("status", "have"), kw.pop("imports", []), files)
    assert state(["/m/Film (2020)/Film.2020.1080p.HuN-X.mkv"]) == state(["/m/Film.2020.1080p.HuN-X/abc.mkv"]) == "have"
    assert state(["/m/Film (2020)/Film (2020) - 1080p.mkv"]) == state(["/m/F/Film.2020.1080p.HuN-Y.mkv"]) == state([]) == "get"
    gone = [{"name": "Film.2020.1080p.HuN-X", "path": None}]
    assert movies.state_of(dict(r, sent=1), "new", gone, []) == "get" and movies.state_of(dict(r, sent=1), "requested", [], []) == "queued"


def test_a_title_with_a_sample_word(tmp_path):
    from app import remover, shows
    title, name = "Trailer Park Boys (2001)", "Trailer.Park.Boys.S01E01.1080p-X"
    assert not importer.is_sample(f"{name}.mkv", title) and not importer.is_sample("Proof.2015.S01E02.mkv", "Proof")
    assert importer.is_sample(f"{name}.sample.mkv", title) and importer.is_sample(f"sample-{name}.mkv", title)
    assert importer.is_sample(f"{name}.mkv", "Something Else")
    d = make(tmp_path / name, {f"{name}.mkv": 90, "sample.mkv": 1})
    files = [str(d / n) for n in (f"{name}.mkv", "sample.mkv")]
    assert importer.episodes(files, shows.file_codes, [], title) == [(["S01E01"], files[0], [])]
    assert importer.episodes(files[1:], shows.file_codes, ["S01E01"], title) == []  # the sample is complete first
    assert list(remover._videos(str(d), title)) == files[:1]
    alone = make(tmp_path / "Proof", {"Proof.mkv": 5})
    assert len(remover._videos(str(alone))) == 1  # a name in another language: then all of it counts, or it would seem to hold nothing
