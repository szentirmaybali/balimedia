import importlib
import os

import pytest

from app import config, db, movies, remover
from tests.test_importer import disk, make  # noqa: F401
from tests.test_qbit import Client
from tests.test_search import TOY

NAME = "Toy.Story.1995.1080p.HuN-A"


@pytest.fixture
def site(monkeypatch, tmp_path, disk):  # noqa: F811
    """A movie on the disk, linked from a finished download that Radarr once started."""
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
    main.server = Client()
    main.qbit_client, main.players = main.server.qbit(), []
    main.tid = db.upsert_title(main.conn, "movie", movies.as_lookup(TOY), in_library=True)
    main.home = disk / "movies/Toy Story (1995)"
    main.film = main.home / f"{NAME}.mkv"
    make(disk / "downloads", {f"{NAME}/{NAME}.mkv": 9000, f"{NAME}/sample/sample.mkv": 10, "other/other.mkv": 50})
    main.home.mkdir()
    os.link(disk / f"downloads/{NAME}/{NAME}.mkv", main.film)
    make(main.home, {f"{NAME}.hu.srt": 5})
    main.item = lambda h, name, **kw: {"hash": h, "name": name, "content_path": str(disk / "downloads" / name), "category": "radarr", "tags": "",
                                       "state": "stalledUP", "progress": 1, "seeding_time": 86400, "ratio": 1.5, **kw}
    main.server.items = [main.item("h1", NAME), main.item("h2", "other")]
    main.show = lambda *paths: setattr(main, "_collection", [{"kind": "movie", "ext_id": 862, "title": "Toy Story", "year": 1995, "added": "", "res": 1080,
                                       "poster": None, "trackers": [], "files": [{"path": str(p), "res": 1080, "quality": "1080p", "size": 9000, "video": "", "audio": "", "subs": "", "release": "", "added": ""} for p in paths]}])
    main.show(main.film)
    main.conn.execute("UPDATE titles SET status = 'have', file_res = 1080")
    main.post = lambda mode, *pick: c.post(f"/titles/{main.tid}/delete", data={"mode": mode, "pick": list(pick)}).text
    main.ident = lambda p=None: remover._identity(str(p or main.film))
    main.row = lambda: db.get_title(main.conn, main.tid)
    return main, c


def test_dialog_tells_what_there_is(site, disk):  # noqa: F811
    main, c = site
    assert "Törlés…" in c.get(f"/title/{main.tid}").text
    page = c.get(f"/titles/{main.tid}/delete").text
    assert str(main.film) in page and "1 felirattal együtt" in page and "1 napja, arány 1.50" in page and "rövid idő" in page
    assert "checked" not in page and "Végleges" in page and "szabadul fel" in page and "other" not in page
    assert main.film.exists() and len(main.server.items) == 2


def test_everywhere(site, disk):  # noqa: F811
    main, c = site
    page = main.post("all", main.ident())
    assert "Törölve" in page and "Felszabadult" in page and "A letöltőből törölve" in page
    assert not main.home.exists() and (disk / "movies").is_dir() and not (disk / f"downloads/{NAME}").exists()
    assert [i["hash"] for i in main.server.items] == ["h2"] and (disk / "downloads/other/other.mkv").exists()
    assert (main.row()["status"], main.row()["file_res"]) == ("new", None) and "Toy Story" not in c.get("/media").text


def test_only_the_library(site, disk):  # noqa: F811
    main, c = site
    page = main.post("library", main.ident())
    assert "Hely nem szabadult fel" in page and not main.home.exists()
    assert (disk / f"downloads/{NAME}/{NAME}.mkv").exists() and len(main.server.items) == 2 and main.row()["status"] == "new"


def test_only_the_lists(site):
    main, c = site
    assert "Elrejtve" in main.post("list")
    assert main.row()["status"] == "hidden" and main.film.exists() and len(main.server.items) == 2


def test_nothing_goes_when_the_client_fails(site):
    main, c = site
    main.server.stuck = True
    assert "semmit nem töröltem" in main.post("all", main.ident()) and main.film.exists()
    main.server.down = True
    assert "nem érhető el" in c.get(f"/titles/{main.tid}/delete").text
    assert "Semmit nem töröltem" in main.post("all", main.ident()) and main.film.exists() and main.row()["status"] == "have"


def test_a_download_with_another_film_stays(site, disk):  # noqa: F811
    main, c = site
    make(disk / f"downloads/{NAME}", {"Second.Film.mkv": 700})
    assert "más videó is van" in c.get(f"/titles/{main.tid}/delete").text
    page = main.post("all", main.ident())
    assert "Hely nem szabadult fel" in page and len(main.server.items) == 2 and not main.film.exists()


def test_only_what_was_ticked_and_listed(site, disk, tmp_path):  # noqa: F811
    main, c = site
    make(main.home, {"Toy - 2160p.mkv": 80, "Toy - 2160p v2.mkv": 60, "Toy - 2160p.srt": 3, "Toy - 2160p v2.srt": 3})
    outside = make(tmp_path / "elsewhere", {"x.mkv": 10}) / "x.mkv"
    (main.home / "link.mkv").symlink_to(outside)
    main.show(main.film, main.home / "Toy - 2160p.mkv", main.home / "Toy - 2160p v2.mkv", outside, main.home / "link.mkv", main.home / "missing.mkv")
    page = c.get(f"/titles/{main.tid}/delete").text
    assert page.count("innen nem törölhető") == 3 and page.count('type="checkbox"') == 3
    for pick in ((), ("1:2",), (main.ident(outside),)):
        assert "Jelöld ki" in main.post("all", *pick)
    assert "Válaszd ki" in main.post("", main.ident())
    main.post("library", main.ident(main.home / "Toy - 2160p.mkv"))
    assert sorted(p.name for p in main.home.iterdir()) == sorted([main.film.name, f"{NAME}.hu.srt", "Toy - 2160p v2.mkv", "Toy - 2160p v2.srt", "link.mkv"])
    assert outside.exists() and main.row()["status"] == "have"


def test_a_file_exchanged_meanwhile_is_kept(site):
    main, c = site
    entry = remover.look([str(main.film)], [], main.cfg.movie_folder, main.cfg.qbit_folder)[0]
    main.film.rename(main.home / "old"), main.film.write_bytes(b"new")
    with pytest.raises(OSError):
        remover.delete_files(entry, main.cfg.movie_folder)
    assert main.film.read_bytes() == b"new"


def test_our_own_download(site, disk):  # noqa: F811
    main, c = site
    main.server.items[0].update(category="balimedia-film", tags="bm-862")
    db.add_release(main.conn, {"guid": "g", "indexer": "TrackerA", "title": NAME + " HUN"}, main.tid)
    db.set_sent(main.conn, main.tid, "g")
    db.add_import(main.conn, main.tid, {"hash": "h1", "name": NAME}, str(main.film), 1080, 9000, None)
    main.post("library", main.ident())
    assert main.import_finished() == 0 and not main.film.exists()  # not put back by itself
    page = c.get(f"/titles/{main.tid}/delete").text  # what is left of it can still be taken out
    assert "a filmek között nincs" in page and "Törlés…" in c.get(f"/titles/{main.tid}/progress").text + c.get(f"/title/{main.tid}").text
    assert "Törölve" in main.post("all", "dl:h1") and [i["hash"] for i in main.server.items] == ["h2"]
    assert db.import_records(main.conn, main.tid) == [] and main.release_rows(main.titles_any_res(main.tid)[0])[0]["state"] == "get"


def test_the_player_still_lists_it(site):
    main, c = site
    source = {"Path": str(main.film), "Size": 9000, "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080}]}
    main.players = [type("P", (), {"name": "jellyfin", "label": "Jellyfin", "refresh": lambda s: None, "shows": lambda s: [],
                                   "movies": lambda s: [{"Id": "1", "Name": "Toy Story", "ProviderIds": {"Tmdb": "862"}, "MediaSources": [source]}]})()]
    main.refresh_media()
    assert main.on_disk_item(862) and main.row()["status"] == "have"
    main.post("all", main.ident())
    main.refresh_media()
    assert main.on_disk_item(862) is None and main.row()["status"] == "new"
