import httpx
import pytest

from app import auth, config, db, detect, langs


def test_languages_from_release_names():
    assert langs.languages_of("Straw.Dogs.2011.1080p.BluRay.HuN-TRiNiTY") == ["hu"]
    assert langs.languages_of("Film.2024.GERMAN.DL.1080p") == ["de"]
    assert langs.languages_of("Film.2024.MULTi.TRUEFRENCH.1080p") == ["fr"]
    assert langs.languages_of("Film.2024.iTA.ENG.1080p") == ["it"]
    assert langs.languages_of("Film.2024.1080p.WEB.H264-GER.HUN") == ["hu", "de"]
    assert langs.languages_of("Hunters.S01.1080p-X") == []  # 'hun' inside a word
    assert langs.languages_of("Germany.1945.1080p") == []
    assert langs.matches("Anything", "") and not langs.matches("Anything", "hu")


def test_settings_seed_from_env_then_db_wins(monkeypatch):
    monkeypatch.setenv("PROWLARR_API_KEY", "abc")
    monkeypatch.setenv("INDEXER_IDS", "1, 2")
    monkeypatch.setenv("RADARR_QUALITY_PROFILE_ID", "7")
    monkeypatch.setenv("HUNGARIAN_ONLY", "false")
    conn = db.connect(":memory:")
    s = config.load(conn)
    assert (s.prowlarr_key, s.indexer_ids, s.radarr_profile, s.language) == ("abc", (1, 2), 7, "")
    config.save(conn, {"indexer_ids": [3], "language": "hu", "unknown": "x"})
    monkeypatch.setenv("PROWLARR_API_KEY", "changed")  # env no longer matters once settings exist
    s = config.load(conn)
    assert (s.prowlarr_key, s.indexer_ids, s.language) == ("abc", (3,), "hu")
    assert not s.configured  # no Sonarr / Radarr key yet


def test_an_old_env_on_a_new_install_is_standalone(monkeypatch):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RADARR_API_KEY", "r")
    conn = db.connect(":memory:")
    assert config.load(conn).standalone and config.load(conn).standalone


def test_configured_and_short_labels():
    s = config.Settings(mode="arr", prowlarr_key="a", radarr_key="b", sonarr_key="c", indexer_ids=(1,), radarr_profile=7,
                        radarr_root="/m", sonarr_profile=7, sonarr_root="/t", tracker_short={"trackerb": "NC"})
    assert s.configured
    assert (s.short("TrackerB"), s.short("TrackerA"), s.short("SomeTracker")) == ("NC", "tracke", "sometr")


def test_password_and_session():
    stored = auth.hash_password("titkos-jelszo")
    assert auth.check_password("titkos-jelszo", stored) and not auth.check_password("rossz", stored)
    assert not auth.check_password("x", None)
    token = auth.make_token("s1", now=1000)
    assert auth.token_ok(token, "s1", now=2000)
    assert not auth.token_ok(token, "s2", now=2000)  # secret changed (password change)
    assert not auth.token_ok(token, "s1", now=1000 + 31 * 86400)  # expired
    assert not auth.token_ok("123.forged", "s1", now=0) and not auth.token_ok(None, "s1")


def test_detect_url_and_key(tmp_path):
    def handler(req):
        if req.url.host == "localhost" and req.url.port == 7878:
            return httpx.Response(200, json={"status": "OK"}) if req.url.path == "/ping" else \
                httpx.Response(200, text="<html><title>Radarr</title></html>")
        if req.url.host == "host.docker.internal" and req.url.port == 8989:  # something else on Sonarr's port
            return httpx.Response(200, text="<title>Other</title>")
        raise httpx.ConnectError("refused")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert detect.find_url("radarr", client) == "http://localhost:7878"
    assert detect.find_url("sonarr", client) is None
    (tmp_path / "radarr").mkdir()
    (tmp_path / "radarr" / "config.xml").write_text("<Config><ApiKey>0123456789abcdef0123456789abcdef</ApiKey></Config>")
    assert detect.find_key("radarr", dirs=[str(tmp_path)]) == "0123456789abcdef0123456789abcdef"
    assert detect.find_key("sonarr", dirs=[str(tmp_path)]) is None


def test_detect_url_behind_a_login():
    def handler(req):
        if req.url.host != "localhost":
            raise httpx.ConnectError("refused")
        if req.url.path == "/":
            return httpx.Response(302, headers={"location": "/login?returnUrl=%2F"})
        return httpx.Response(200, text="<title>Login - Prowlarr</title>" if req.url.path == "/login" else "")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert detect.find_url("prowlarr", client) == "http://localhost:9696"
    assert detect.find_url("radarr", client) is None


@pytest.mark.parametrize("status,body,ok,text", [
    (200, {"appName": "Radarr", "version": "6.0"}, True, "Radarr 6.0"),
    (200, {"appName": "Sonarr", "version": "4.0"}, False, "nem Radarr"),
    (401, {}, False, "rossz API-kulcs"),
])
def test_detect_check(status, body, ok, text):
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))
    got_ok, msg = detect.check("radarr", "http://r:7878", "key", client)
    assert got_ok == ok and text in msg


def test_login_gate_and_settings_flow(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)

    assert c.get("/").headers["location"] == "/login"
    assert "Hozd létre a fiókod" in c.get("/login").text
    assert c.post("/login", data={"username": "bali", "password": "rovid", "password2": "rovid"}).status_code == 401
    assert c.post("/login", data={"username": "x", "password": "jelszo-123", "password2": "jelszo-123"}).status_code == 401
    r = c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    assert r.status_code == 303
    assert c.get("/").headers["location"] == "/settings"  # logged in, but nothing set up yet
    assert c.get("/settings").status_code == 200

    c.cookies.clear()
    assert c.post("/login", data={"username": "bali", "password": "rossz-jelszo"}).status_code == 401
    assert c.post("/login", data={"username": "masik", "password": "jelszo-123"}).status_code == 401
    assert c.post("/login", data={"username": "Bali", "password": "jelszo-123"}).status_code == 303

    r = c.post("/settings", data={"prowlarr_url": "http://p:9696", "prowlarr_key": "k1", "radarr_url": "http://r:7878",
                                  "sonarr_url": "http://s:8989", "language": "de", "poll_minutes": "1",
                                  "min_resolution": "720"})
    assert r.headers["location"] == "/settings?saved=1"
    assert (main.cfg.prowlarr_key, main.cfg.language, main.cfg.poll_minutes, main.cfg.min_resolution) == ("k1", "de", 5, 720)
    c.post("/settings", data={"prowlarr_url": "http://p:9696", "prowlarr_key": "", "radarr_url": "http://r:7878",
                              "sonarr_url": "http://s:8989"})
    assert main.cfg.prowlarr_key == "k1"  # empty key field keeps the saved key
    assert "k1" not in c.get("/settings").text  # saved keys never go back to the browser
    c.post("/settings", data={"prowlarr_url": "http://p:9696", "radarr_url": "http://r:7878", "sonarr_url": "http://s:8989",
                              "indexers_shown": "1", "indexer": "1", "cat_1_series": ["100007", "100041"], "cat_1_movie": "2000",
                              "catlang_1": "1"})
    assert main.cfg.categories == {"1": {"series": [100007, 100041], "movie": [2000], "native": True}}
    caps = {"categories": [{"id": 2000, "name": "Movies", "subCategories": []}, {"id": 5000, "name": "TV", "subCategories": []},
                           {"id": 100007, "name": "Sorozat/Hun/SD"}, {"id": 100041, "name": "Sorozat/Hun/HD"}]}
    monkeypatch.setattr(main, "_options", lambda v: {"indexers": [{"id": 1, "name": "TrackerA", "protocol": "x", "enable": True,
                                                                  "capabilities": caps}]})
    page = c.get("/settings").text
    assert "sorozat: Sorozat/Hun/SD, Sorozat/Hun/HD" in page and 'name="cat_1_series" value="100041"' in page

    r = c.post("/logout", headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"] == "/login"


def test_older_install_picks_username_with_its_password(monkeypatch, tmp_path):
    """A password set before usernames existed keeps working; the first login chooses the username."""
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    config.set_raw(main.conn, "password_hash", auth.hash_password("regi-jelszo"))
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    assert "Válassz felhasználónevet" in c.get("/login").text
    assert c.post("/login", data={"username": "bali", "password": "rossz-jelszo"}).status_code == 401
    assert config.get_raw(main.conn, "username") is None  # a wrong password must not claim the name
    assert c.post("/login", data={"username": "bali", "password": "regi-jelszo"}).status_code == 303
    assert config.get_raw(main.conn, "username") == "bali"
    c.cookies.clear()
    assert c.post("/login", data={"username": "masvalaki", "password": "regi-jelszo"}).status_code == 401
    # change the username only (empty new password keeps the old one)
    c.post("/login", data={"username": "bali", "password": "regi-jelszo"})
    c.post("/settings/password", data={"current": "regi-jelszo", "username": "bali2", "new": "", "new2": ""})
    assert config.get_raw(main.conn, "username") == "bali2"
    assert auth.check_password("regi-jelszo", config.get_raw(main.conn, "password_hash"))


def test_category_options_put_tracker_categories_in_both_lists():
    idx = {"capabilities": {"categories": [
        {"id": 2000, "name": "Movies", "subCategories": [{"id": 2040, "name": "Movies/HD"}]},
        {"id": 5000, "name": "TV", "subCategories": [{"id": 5040, "name": "TV/HD"}]},
        {"id": 100041, "name": "Sorozat/Hun/HD"}, {"id": 100037, "name": "Film/Hun/1080p"}]}}
    o = config.category_options(idx)
    assert o["movie"] == [(2000, "Movies"), (2040, "Movies/HD"), (100037, "Film/Hun/1080p"), (100041, "Sorozat/Hun/HD")]
    assert o["series"][:2] == [(5000, "TV"), (5040, "TV/HD")] and (100041, "Sorozat/Hun/HD") in o["series"]
    assert config.category_options({}) == {"movie": [], "series": []}


def test_menu_counts_new_episodes(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "arr"})
    main.reconfigure()
    assert 'class="count"' not in c.get("/settings").text  # nothing new: no brackets

    with main.lock:
        tid = db.upsert_title(main.conn, "series", {"tvdbId": 1, "title": "Lawmen"}, in_library=True)
        db.add_release(main.conn, {"guid": "g1", "indexer": "TrackerA", "title": "Lawmen.S01.1080p.WEB.HUN-X"}, tid)
        db.add_release(main.conn, {"guid": "g2", "indexer": "TrackerB", "title": "Lawmen.S02E01.1080p.WEB.HUN-X"}, tid)
        db.set_library_state(main.conn, tid, "have", arr_id=1, missing=["S01E02", "S01E03", "S02E01"])
    assert '<span class="count">(03)</span>' in c.get("/settings").text
    assert '<span class="count">(02)</span>' in c.get("/settings?tracker=TrackerA").text  # follows the tracker filter
