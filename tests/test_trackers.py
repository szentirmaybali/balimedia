from app import config, db, trackers


def ix(iid, name, enable=True):
    return {"id": iid, "name": name, "enable": enable}


def test_changes_new_renamed_gone():
    known = {"1": "TrackerA", "2": "TrackerB", "9": "Old"}
    now = [ix(1, "TrackerA"), ix(2, "TrackerB2"), ix(3, "TrackerC"), ix(4, "Off", enable=False)]
    found = trackers.changes(known, now, watched=(1, 9))
    assert [i["name"] for i in found["new"]] == ["TrackerC"]  # a tracker switched off in Prowlarr is not news
    assert found["renamed"] == [("2", "TrackerB", "TrackerB2")]
    assert found["gone"] == ["Old"]


def test_first_known_counts_set_up_trackers_as_seen():
    now = [ix(1, "TrackerA"), ix(2, "TrackerB"), ix(3, "TrackerC")]
    assert trackers.first_known(now, watched=(1,), configured={"trackerb": "x"}) == {"1": "TrackerA", "2": "TrackerB"}


def test_rename_keys_and_in_arr():
    assert trackers.rename_keys({"trackerb": "TB", "trackera": "TA"}, "TrackerB", "TrackerB2") == {"trackerb2": "TB", "trackera": "TA"}
    arr = [{"name": "TrackerA (Prowlarr)"}]
    assert trackers.in_arr("TrackerA", arr) and not trackers.in_arr("TrackerC", arr)
    assert trackers.in_arr("TrackerA", None) is None  # the app did not answer


def test_sync_banner_rename_and_seen(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    with main.lock:
        config.save(main.conn, {"prowlarr_key": "a", "radarr_key": "b", "sonarr_key": "c", "indexer_ids": [1, 2],
                                "radarr_profile": 7, "radarr_root": "/m", "sonarr_profile": 7, "sonarr_root": "/t",
                                "tracker_short": {"trackerb": "TB"},
                                "nfo_urls": {"trackerb": "https://tracker.example/nfo?id={id}"}})
    main.reconfigure()
    listing = [ix(1, "TrackerA"), ix(2, "TrackerB"), ix(3, "TrackerC")]
    monkeypatch.setattr(main.Prowlarr, "indexers", lambda self: listing)  # survives reconfigure()

    main.sync_trackers()  # first run: the watched ones are seen, TrackerC was added before the upgrade
    assert [i["name"] for i in main._tracker_news["new"]] == ["TrackerC"]

    listing[1] = ix(2, "TrackerB2")  # renamed in Prowlarr
    main.sync_trackers()
    assert main.cfg.tracker_short == {"trackerb2": "TB"}
    assert main.cfg.nfo_urls == {"trackerb2": "https://tracker.example/nfo?id={id}"}

    main.sync_trackers(seen=True)  # the user saved the tracker list
    assert main._tracker_news == {"new": [], "gone": []}
    with main.lock:
        assert config.get_raw(main.conn, "known_indexers") == {"1": "TrackerA", "2": "TrackerB2", "3": "TrackerC"}

    del listing[0]  # watched TrackerA deleted from Prowlarr: the poll skips it
    asked = []
    monkeypatch.setattr(main.ingest, "run", lambda conn, p, libs, ids, *a: asked.append(ids) or {"new": 0, "matched": 0})
    monkeypatch.setattr(main, "translate", lambda: None)
    monkeypatch.setattr(main, "refresh_collection", lambda: None)
    main.poll_once()
    assert asked == [[2]] and main._tracker_news["gone"] == ["TrackerA"]
    with main.lock:
        assert db.trackers(main.conn) == []


def test_nfo_test_reads_its_own_row(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    seen = []
    monkeypatch.setattr(main, "nfo_test", lambda indexer, template: seen.append((indexer, template)) or "ok")
    form = {"nfo_trackera": "", "nfo_trackerb": "https://tracker.example/nfo?id={id}", "indexer": "2", "field": "nfo_trackerb"}
    assert c.post("/settings/nfo-test", data=form).text == "ok"
    assert seen == [(2, "https://tracker.example/nfo?id={id}")]  # not the first row's empty field
