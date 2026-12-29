import os
import re

from app import config, db, media
from tests.test_importer import make
from tests.test_show_download import FILES, PACK
from tests.test_show_import import HOME, start

E = [f"S04E0{n}" for n in (1, 2, 3)]


def inside(main, tmp_path):
    """The downloads get a folder of their own: one that lies right in the download folder is never touched."""
    config.save(main.conn, {"qbit_folder": str(tmp_path)})
    main.cfg = config.load(main.conn)


def ready(monkeypatch, tmp_path, ours=True):
    """Three episodes on the disk out of one season pack that is still shared; ours=False: Sonarr's, known from the player."""
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    inside(main, tmp_path)
    c.post(f"/titles/{tid}/show/4")
    finish(*FILES[PACK], all_done=True)
    files = [str(tmp_path / "media/tv" / f) for f in tree()]
    tmdb = main._own_show(tid)["tmdb_id"]

    class Player:  # it lists everything until its next scan
        name, label, refresh, movies = "p", "P", lambda s: None, lambda s: []
        extra = []

        def shows(self):
            eps = [{"s": 4, "e": n + 1, "to": None, "w": 1920, "h": 1080, "files": [f]} for n, f in enumerate(files)] + self.extra
            return [{"Id": "1", "Name": "Tulsa King", "ProviderIds": {"Tmdb": str(tmdb)}, "Episodes": eps, "Path": "/x/Tulsa King (2022)"}]
    main.players = [Player()]
    if not ours:
        main.conn.execute("DELETE FROM episodes"), main.conn.execute("DELETE FROM grabs"), main.conn.commit()
    main.refresh_media()

    def delete(mode, *codes, seen=None):
        page = c.get(f"/titles/{tid}/delete", params={"code": codes}).text
        seen = seen or re.search('name="seen" value="(.*?)"', page)[1]
        return page, c.post(f"/titles/{tid}/delete", data={"mode": mode, "code": codes, "seen": seen}).text
    return main, c, server, tid, tree, delete


def test_one_episode_from_the_library(monkeypatch, tmp_path):
    main, c, server, tid, tree, delete = ready(monkeypatch, tmp_path)
    page = c.get(f"/titles/{tid}/show/4").text
    assert page.count('name="code"') == 3 and "Részek törlése…" in page and "Sorozat törlése…" in c.get(f"/title/{tid}").text
    dialog, done = delete("library", E[1])
    assert "Tulsa King S04E02" in dialog and "Tulsa King S04E01" not in dialog and "a letöltőben mindenképp marad" in dialog
    assert 'value="all"' not in dialog and 'value="list"' not in dialog and "checked" not in dialog
    assert "Hely nem szabadult fel" in done and len(tree()) == 2 and len(server.items) == 1
    main.refresh_media()  # the player still lists it
    assert main.import_finished() == 0 and set(main.have_eps(main._own_show(tid))) == {E[0], E[2]} and E[1] in db.settled(main.conn, tid)
    assert main._own_show(tid)["followed"] and main._own_show(tid)["status"] == "have"
    assert "S04E02" not in c.get(f"/titles/{tid}/delete").text  # not listed any more


def test_the_pack_goes_only_with_every_episode_of_it(monkeypatch, tmp_path):
    main, c, server, tid, tree, delete = ready(monkeypatch, tmp_path)
    _, done = delete("all", *E[:2])  # sent by hand: the pack stays
    assert "A letöltőből törölve" not in done and len(server.items) == 1 and len(tree()) == 1
    assert all((tmp_path / "downloads" / f).exists() for f in FILES[PACK])


def test_a_whole_season_everywhere(monkeypatch, tmp_path):
    for n, ours in enumerate((True, False)):
        main, c, server, tid, tree, delete = ready(monkeypatch, make(tmp_path / str(n), {}) if (tmp_path / str(n)).mkdir() else tmp_path / str(n), ours)
        root = tmp_path / str(n)
        make(root / "media/tv/Tulsa King (2022)", {".plexmatch": 9})
        dialog, done = delete("all", *E)
        assert "S04E01–E03" in dialog and "Mindenhonnan" in dialog and "3 napnál rövidebb" in dialog
        assert "Felszabadult" in done and "A letöltőből törölve" in done and not server.items and not tree()
        assert (root / "media/tv").is_dir() and not (root / "media/tv/Tulsa King (2022)").exists()
        assert not any((root / "downloads" / f).exists() for f in FILES[PACK])
        main.refresh_media()
        assert db.settled(main.conn, tid) == set(E) and main._own_show(tid)["status"] == "new" and db.grabs_of(main.conn, tid) == []


def test_the_whole_series(monkeypatch, tmp_path):
    main, c, server, tid, tree, delete = ready(monkeypatch, tmp_path)
    dialog, done = delete("list")
    assert "az egész sorozat" in dialog and all(f'value="{m}"' in dialog for m in ("list", "library", "all"))
    assert "Lekerült" in done and len(tree()) == 3 and len(server.items) == 1
    t = main._own_show(tid)
    assert t["status"] == "hidden" and not t["followed"]
    make(tmp_path / "media/tv" / HOME, {"note.txt": 1})  # not ours: its folder stays
    assert "Törölve" in delete("all")[1] and not server.items and tree() == [f"{HOME}/note.txt"]


def test_nothing_goes_when_something_is_wrong(monkeypatch, tmp_path):
    main, c, server, tid, tree, delete = ready(monkeypatch, tmp_path)
    assert "megváltozott" in delete("all", *E, seen="old")[1] and "Válaszd ki" in delete("", *E)[1] and "Válaszd ki" in delete("list", *E)[1]
    server.fail = "delete"
    assert "semmit nem töröltem" in delete("all", *E)[1]
    server.fail = "info"
    dialog, done = delete("all", *E)
    assert 'value="all"' not in dialog and "Semmit nem töröltem" in done
    assert len(tree()) == 3 and len(server.items) == 1 and main._own_show(tid)["followed"]


def test_a_file_with_two_episodes_goes_only_as_a_whole(monkeypatch, tmp_path):
    main, c, server, tid, tree, delete = ready(monkeypatch, tmp_path)
    make(tmp_path / "media/tv" / HOME, {"double.mkv": 5}), make(tmp_path / "away", {"far.mkv": 5})
    main.players[0].extra = [{"s": 4, "e": 4, "to": 5, "w": 1920, "h": 1080, "files": [str(tmp_path / "media/tv" / HOME / "double.mkv")]},
                             {"s": 4, "e": 6, "to": None, "w": 1920, "h": 1080, "files": [str(tmp_path / "away/far.mkv")]}]
    main.refresh_media()
    dialog, done = delete("library", "S04E04", "S04E06")
    assert "más részt is tartalmaz: S04E05" in dialog and "nincs a beállított médiamappában" in dialog and "nincs mit törölni" in done
    delete("library", "S04E04", "S04E05")
    assert not any("double" in f for f in tree()) and len(tree()) == 3 and (tmp_path / "away/far.mkv").exists()


def test_a_running_download_is_cancelled(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    inside(main, tmp_path)
    c.post(f"/titles/{tid}/show/4")
    make(tmp_path / "downloads", {f: 10 for f in FILES[PACK]})
    item = next(iter(server.items))
    dialog = c.get(f"/titles/{tid}/delete", params={"code": E[:1]}).text
    assert "mindenképp marad" in dialog and 'class="danger"' not in dialog
    os.link(tmp_path / "downloads" / FILES[PACK][0], tmp_path / "linked.mkv")  # in use under another name
    assert main._show_removable(main._own_show(tid), E)["running"] == []
    os.remove(tmp_path / "linked.mkv")
    seen = main._show_removable(main._own_show(tid), E)["seen"]
    assert "Törölve" in c.post(f"/titles/{tid}/delete", data={"mode": "all", "code": E, "seen": seen}).text and item not in server.items
    assert main._own_show(tid)["status"] == "new" and main.coming_of(tid) == set() and db.settled(main.conn, tid) == set(E)


def test_players_give_the_files():
    item = {"Id": "1", "Name": "X", "ProviderIds": {"Tmdb": "5"}, "Episodes": [{"s": 1, "e": 1, "to": 2, "w": 1920, "h": 1080, "files": ["/a"]}, {"s": 1, "e": 3, "to": None, "w": 1280, "h": 720}]}
    show = media.shows([item], "p")[0]
    assert show["paths"] == {"S01E01": ["/a"], "S01E02": ["/a"], "S01E03": []}
    assert media.shows_without_gone([show], lambda p: True)[0]["eps"] == {"S01E03": 720}
