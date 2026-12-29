"""app.setup: what the installer has done to the freshly started apps."""
import json
import os
from urllib.parse import parse_qs

import httpx
import pytest

from app import auth, config, db, detect, setup


def test_prowlarr_gets_the_account_once(monkeypatch):
    monkeypatch.setattr(detect, "find_key", lambda app: "k" * 32)
    host, puts = {"id": 1, "authenticationMethod": "none", "port": 9696}, []

    def server(req):
        assert req.headers["X-Api-Key"] == "k" * 32
        if req.method == "PUT":
            puts.append(json.loads(req.content)), host.update(authenticationMethod="forms")
            return httpx.Response(202)
        return httpx.Response(200, json=host)
    for _ in range(2):
        assert setup.set_up_prowlarr("http://p", "bali", "jelszo-123", httpx.MockTransport(server), 0) == "k" * 32
    assert len(puts) == 1 and puts[0]["port"] == 9696 and puts[0]["password"] == puts[0]["passwordConfirmation"] == "jelszo-123"
    monkeypatch.setattr(detect, "find_key", lambda app: None)
    with pytest.raises(setup.SetupError):
        setup.set_up_prowlarr("http://p", "bali", "x", httpx.MockTransport(server), 0)


def test_qbit_password_is_changed_once():
    account, logins = ["admin", "first"], []

    def server(req):
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        if req.url.path.endswith("/login"):
            logins.append(form["username"])
            good = [form["username"], form["password"]] == account
            return httpx.Response(200, text="Ok." if good else "Fails.")
        if req.url.path.endswith("/setPreferences"):
            new = json.loads(form["json"])
            assert new["save_path"] == "/data/downloads"
            account[:] = [new["web_ui_username"], new["web_ui_password"]]
        return httpx.Response(200)
    go = lambda first: setup.set_up_qbit("http://q", "bali", 'a"b\\c', first, "/data/downloads", httpx.MockTransport(server), 0)
    go("first")
    assert account == ["bali", 'a"b\\c'] and logins == ["bali", "admin", "bali"]
    go("first")
    assert len(logins) == 4  # the first password is not tried again: it bans after a few
    account[:] = ["x", "y"]
    with pytest.raises(setup.SetupError):
        go("")


def test_jellyfin_wizard():
    state = {"done": False, "libs": [], "keys": [], "calls": []}

    def server(req):
        path, q = req.url.path, req.url.params
        state["calls"].append(f"{req.method} {path}")
        if path == "/System/Info/Public":
            return httpx.Response(200, json={"StartupWizardCompleted": state["done"]})
        if path == "/Startup/Complete":
            state["done"] = True
        if path.startswith("/Startup/"):
            return httpx.Response(200, json={}) if req.method == "GET" else httpx.Response(204)
        if path == "/Users/AuthenticateByName":
            return httpx.Response(200, json={"AccessToken": "T"}) if json.loads(req.content)["Pw"] == "jelszo-123" else httpx.Response(401)
        assert 'Token="T"' in req.headers["Authorization"]
        if path == "/Library/VirtualFolders":
            if req.method == "POST":
                state["libs"].append({"Name": q["name"], "Locations": [q["paths"]], "kind": q["collectionType"]})
            return httpx.Response(200, json=state["libs"])
        if req.method == "POST":
            state["keys"].append({"AppName": q["app"], "AccessToken": "KEY"})
        return httpx.Response(200, json={"Items": state["keys"]})
    folders = {"movie_folder": "/data/media/movies", "show_folder": "/data/media/tv"}
    go = lambda pw="jelszo-123": setup.set_up_jellyfin("http://j", "bali", pw, folders, "hu", httpx.MockTransport(server), 0)
    assert go() == go() == "KEY"
    assert [(i["Name"], i["kind"]) for i in state["libs"]] == [("Filmek", "movies"), ("Sorozatok", "tvshows")]
    assert state["calls"].count("POST /Startup/User") == 1 and len(state["keys"]) == 1
    with pytest.raises(setup.SetupError, match="más fiókkal"):
        go("masik-jelszo")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    c = db.connect(str(tmp_path / "t.db"))
    config.save(c, {"prowlarr_url": "http://p", "qbit_folder": str(tmp_path / "downloads"), "movie_folder": str(tmp_path / "movies"), "show_folder": str(tmp_path / "tv")})
    return c


def test_apps(conn, monkeypatch, capsys):
    monkeypatch.setattr(setup, "set_up_prowlarr", lambda *a: "pkey")
    monkeypatch.setattr(setup, "set_up_qbit", lambda *a: None)
    monkeypatch.setattr(setup, "set_up_jellyfin", lambda *a: (_ for _ in ()).throw(setup.SetupError("nem válaszol")))
    monkeypatch.setattr(setup.tmdb.Tmdb, "check", lambda self: (True, "rendben"))
    setup.apps(conn, {"user": "bali", "password": "jelszo-123", "tmdb": "tkey", "jellyfin": "1"})
    out, cfg = capsys.readouterr().out, config.load(conn)
    assert "bad\tJellyfin: nem válaszol" in out and "jelszo" not in out and "tkey" not in out and "pkey" not in out
    assert (cfg.prowlarr_key, cfg.tmdb_key, cfg.qbit_user, cfg.qbit_password, cfg.jellyfin_key) == ("pkey", "tkey", "bali", "jelszo-123", "")
    assert auth.check_password("jelszo-123", config.get_raw(conn, "password_hash"))
    setup.apps(conn, {"user": "masik", "password": "masik-jelszo", "tmdb": ""})  # again: the account stays
    assert config.get_raw(conn, "username") == "bali" and config.load(conn).tmdb_key == "tkey"


def test_trackers(conn, capsys):
    found = []
    def server(req):
        if req.url.path.endswith("/indexer"):
            return httpx.Response(200, json=found)
        return httpx.Response(200, json=[{}] * 15) if req.url.params["indexerIds"] == "1" else httpx.Response(500)
    setup.trackers(conn, httpx.MockTransport(server))
    assert capsys.readouterr().out.startswith("none\t") and not config.load(conn).indexer_ids
    found += [{"id": 1, "name": "TrackerA", "enable": True}, {"id": 2, "name": "TrackerB", "enable": True}, {"id": 3, "name": "Off", "enable": False}]
    setup.trackers(conn, httpx.MockTransport(server))
    assert "TrackerA: 15 friss" in (out := capsys.readouterr().out) and "warn\tTrackerB" in out
    assert config.load(conn).indexer_ids == (1, 2) and config.get_raw(conn, "known_indexers") == {"1": "TrackerA", "2": "TrackerB"}


def test_folders(conn, tmp_path, capsys):
    setup.folders(conn)
    assert capsys.readouterr().out.startswith("bad\t")
    for d in ("downloads", "movies", "tv"):
        (tmp_path / d).mkdir()
    setup.folders(conn)
    assert capsys.readouterr().out.startswith("ok\t") and not [f for d in ("downloads", "movies", "tv") for f in os.listdir(tmp_path / d)]
