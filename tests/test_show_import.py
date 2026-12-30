import json
import os

from app import config, db, importer, plex, shows
from tests.test_importer import make
from tests.test_show_download import BIG, FILES, PACK, with_client

HOME = "Tulsa King (2022)/Season 04"


def start(monkeypatch, tmp_path, *names):
    main, c, server, tid = with_client(monkeypatch, tmp_path, *names)
    (tmp_path / "downloads").mkdir(), (tmp_path / "media").mkdir()
    with main.lock:
        config.save(main.conn, {"show_folder": str(tmp_path / "media/tv"), "qbit_folder": str(tmp_path / "downloads")})
    main.cfg = config.load(main.conn)
    server.folder = str(tmp_path / "downloads")
    main.players = []
    c.get(f"/titles/{tid}/show/4")

    def finish(*files, all_done=False):
        """These files of the download are complete now."""
        make(tmp_path / "downloads", {f: 900 for f in files})
        server.done |= dict.fromkeys(files, 1)
        for i in server.items.values():
            i["state"] = "stalledUP" if all_done else i["state"]
        return main.import_finished()
    tree = lambda: sorted(str(p.relative_to(tmp_path / "media/tv")) for p in (tmp_path / "media/tv").rglob("*") if p.is_file())
    return main, c, server, tid, finish, tree


def test_episodes_are_placed_as_they_finish(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    c.post(f"/titles/{tid}/show/4")
    make(tmp_path / "downloads", {FILES[PACK][1]: 10})  # half there
    assert finish(FILES[PACK][0]) == 1 and tree() == [f"{HOME}/Tulsa King S04E01 - 1080p.mkv"]
    assert os.path.samefile(tmp_path / "media/tv" / tree()[0], tmp_path / "downloads" / FILES[PACK][0])
    assert finish() == 0  # not again
    assert db.get_title(main.conn, tid)["status"] == "requested"
    page = c.get(f"/titles/{tid}/show/4").text
    assert "megvan · 1080p" in page and "letöltőben" in page
    assert "S04E02–E03" in c.get(f"/titles/{tid}/actions").text
    assert finish(*FILES[PACK], all_done=True) == 2 and len(tree()) == 3
    assert db.get_title(main.conn, tid)["status"] == "have" and "Tulsa King" in c.get("/requests").text  # may go on
    main.conn.execute("UPDATE titles SET tv_status = 'Ended'")
    page = c.get("/requests").text
    assert f'id="t{tid}"' not in page and "S04E01–E03 · 1080p" in page  # only among what arrived
    assert "letöltés 50%" not in c.get(f"/title/{tid}").text and ">megvan</span>" in c.get(f"/titles/{tid}/show/4").text
    main.sync_downloads()
    server.items.clear()  # taken out of the client: the library does not change
    main.qbit_client._cache = (0, [])
    main.sync_downloads()
    assert db.get_title(main.conn, tid)["status"] == "have" and main.have_eps(main._own_show(tid)) == {f"S04E0{n}": 1080 for n in (1, 2, 3)}


def test_what_was_switched_off_is_missing_again(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    c.post(f"/titles/{tid}/show/4")
    next(iter(server.items.values()))["files"][FILES[PACK][2]] = 0  # the user, in the client
    make(tmp_path / "downloads", {FILES[PACK][2]: 10})
    finish(*FILES[PACK][:2], all_done=True)
    assert len(tree()) == 2 and main.coming_of(tid) == set() and db.get_title(main.conn, tid)["status"] == "have"
    assert "Hiányzók letöltése · 1 rész" in c.get(f"/titles/{tid}/show/4").text
    c.post(f"/titles/{tid}/show/4")  # out of the same pack
    assert main.coming_of(tid) == {"S04E03"} and db.get_title(main.conn, tid)["status"] == "requested"
    assert finish(FILES[PACK][2], all_done=True) == 1 and len(tree()) == 3 and db.get_title(main.conn, tid)["status"] == "have"


def test_a_deleted_episode_stays_deleted_until_asked_for(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    c.post(f"/titles/{tid}/show/4")
    finish(*FILES[PACK], all_done=True)
    os.remove(tmp_path / "media/tv" / tree()[1])
    main.players = [type("P", (), {"name": "p", "label": "P", "movies": lambda s: [], "shows": lambda s: [], "refresh": lambda s: None})()]
    os.rename(tmp_path / "media/tv", tmp_path / "media/away")  # an unplugged disk is not an emptied library
    main.refresh_media()
    os.rename(tmp_path / "media/away", tmp_path / "media/tv")
    assert len(main.have_eps(main._own_show(tid))) == 3
    main.refresh_media()
    assert sorted(main.have_eps(main._own_show(tid))) == ["S04E01", "S04E03"] and finish() == 0 and len(tree()) == 2
    c.post(f"/titles/{tid}/show/4", data={"ep": 2})
    assert finish() == 1 and len(tree()) == 3


def test_problems_are_shown_and_tried_again(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, "Tulsa.King.S04.1080p.HUN-RAR")
    c.post(f"/titles/{tid}/grab", data={"guid": "Tulsa.King.S04.1080p.HUN-RARTrackerA", "season": "4"})
    assert finish("a.rar", "a.r00", all_done=True) == 0
    page = c.get(f"/titles/{tid}/actions").text
    assert "tömörített kiadás" in page and "Újra" in page and db.get_title(main.conn, tid)["status"] == "requested"
    assert "tömörített kiadás" in c.post(f"/titles/{tid}/import").text


def test_a_season_out_of_a_big_pack_and_a_file_without_a_code(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, BIG)
    c.post(f"/titles/{tid}/show/4", data={"ep": 2})
    make(tmp_path / "downloads", {FILES[BIG][0]: 10})  # a piece of a file that is switched off
    assert finish(FILES[BIG][3], all_done=True) == 1 and tree() == [f"{HOME}/Tulsa King S04E02 - 1080p.mkv"]
    d = make(tmp_path / "x", {"blind.mkv": 9, "blind.hun.srt": 2, "sample.mkv": 1})
    files = [str(d / n) for n in ("blind.mkv", "blind.hun.srt", "sample.mkv")]
    assert importer.episodes(files, shows.file_codes, ["S04E02"]) == [(["S04E02"], files[0], [files[1]])]
    assert importer.episodes(files, shows.file_codes, []) == []


def test_names(tmp_path):
    d = make(tmp_path / "x", {"a.s01e01-e02.avi": 9, "a.s01e01-e02.hun.srt": 2})
    (codes, video, subs), = importer.episodes([str(p) for p in d.iterdir()], shows.file_codes, [])
    path = importer.place_episode(video, subs, str(tmp_path / "tv"), "CSI: X", None, codes, 0)
    assert path == str(tmp_path / "tv/CSI - X/Season 01/CSI - X S01E01-E02.avi") and os.path.exists(path[:-4] + ".hu.srt")
    ok, why = importer.check(str(tmp_path / "x"), str(tmp_path), str(tmp_path / "nincs/tv"))
    assert not ok and "nincs/tv" in why and importer.check(str(tmp_path / "x"), str(tmp_path), str(tmp_path / "uj"))[0]


def test_joins_the_folder_the_player_already_has(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    tv = tmp_path / "media/tv"
    (tv / "Tulsa King" / "Season 4").mkdir(parents=True)
    tmdb_id = main._own_show(tid)["tmdb_id"]
    show = {"Id": "1", "Name": "Tulsa királya", "ProviderIds": {"Tmdb": str(tmdb_id)}, "Path": "/elsewhere/Tulsa King",
            "Episodes": [{"s": 3, "e": 1, "to": None, "w": 1920, "h": 1080}]}
    main.players = [type("P", (), {"name": "p", "label": "P", "movies": lambda s: [], "shows": lambda s: [show], "refresh": lambda s: None})()]
    c.post(f"/titles/{tid}/show/4", data={"ep": 1})
    assert finish(FILES[PACK][0], all_done=True) == 1  # just started: the player is asked before placing anything
    assert tree() == ["Tulsa King/Season 4/Tulsa King S04E01 - 1080p.mkv"]


def test_known_folders(tmp_path):
    video = str(make(tmp_path / "x", {"a.mkv": 9}) / "a.mkv")
    tv = tmp_path / "tv"
    (tv / "Show" / "Specials").mkdir(parents=True)
    place = lambda codes, known: os.path.relpath(importer.place_episode(video, [], str(tv), "Show", 2024, codes, 0, known), tv)
    assert place(["S00E01"], "Show") == "Show/Specials/Show S00E01.mkv"
    assert place(["S01E01"], "Show") == "Show/Season 01/Show S01E01.mkv"
    assert place(["S01E01"], "Another library") == "Show (2024)/Season 01/Show S01E01.mkv"  # not among our series
    assert place(["S01E01"], "..").startswith("Show (2024)/")
    assert plex.folder_of("/m/tv/Show/Season 1/a.mkv") == "/m/tv/Show" == plex.folder_of("/m/tv/Show/a.mkv") and plex.folder_of(None) is None


def test_a_series_that_came_from_sonarr(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    left = [f"S0{s}E{n:02d}" for s in (1, 2, 4) for n in range(1, 11)]
    for column in ("arr_id INTEGER", "missing TEXT NOT NULL DEFAULT '[]'", "queued TEXT NOT NULL DEFAULT '[]'"):  # as in the user's database
        main.conn.execute(f"ALTER TABLE titles ADD COLUMN {column}")
    main.conn.execute("UPDATE titles SET status = 'have', arr_id = 7, missing = ?, queued = ? WHERE id = ?", (json.dumps(left), '["S04E09"]', tid))
    kept = main.qbit_client, main.prowlarr, main.tmdb_client
    main.reconfigure()  # as at every start
    main.players, (main.qbit_client, main.prowlarr, main.tmdb_client) = [], kept
    for lib in main.libs.values():
        lib.client = main.tmdb_client
    main.templates.env.globals["can_download"] = True
    c.get(f"/titles/{tid}/show/4")
    c.post(f"/titles/{tid}/show/4")
    page = c.get("/requests").text
    assert "S04E01–E03 · letöltés 50%" in page and "hiányzik" not in page and ">Új részek</button>" not in page
    main.qbit_client, client = None, main.qbit_client
    assert ">letöltve<" not in c.get("/requests").text  # nothing is known without the client
    main.qbit_client = client
    finish(*FILES[PACK], all_done=True)
    assert db.get_title(main.conn, tid)["status"] == "have"  # not left waiting for ever
