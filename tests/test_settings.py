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
    monkeypatch.setenv("MIN_RESOLUTION", "720")
    monkeypatch.setenv("HUNGARIAN_ONLY", "false")
    conn = db.connect(":memory:")
    s = config.load(conn)
    assert (s.prowlarr_key, s.indexer_ids, s.min_resolution, s.language) == ("abc", (1, 2), 720, "")
    config.save(conn, {"indexer_ids": [3], "language": "hu", "unknown": "x"})
    monkeypatch.setenv("PROWLARR_API_KEY", "changed")  # env no longer matters once settings exist
    s = config.load(conn)
    assert (s.prowlarr_key, s.indexer_ids, s.language) == ("abc", (3,), "hu")
    assert not s.configured  # no TMDB key yet


def test_short_labels():
    s = config.Settings(tracker_short={"trackerb": "NC"})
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
    def finds(title):
        def handler(req):
            if req.url.host != "localhost" or req.url.port != 9696:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json={"status": "OK"}) if req.url.path == "/ping" else httpx.Response(200, text=f"<html><title>{title}</title></html>")
        return detect.find_url(httpx.Client(transport=httpx.MockTransport(handler)))
    assert finds("Prowlarr") == "http://localhost:9696" and finds("Other") is None  # something else on its port
    assert detect.find_key(dirs=[str(tmp_path)]) is None
    (tmp_path / "prowlarr").mkdir()
    (tmp_path / "prowlarr" / "config.xml").write_text("<Config><ApiKey>0123456789abcdef0123456789abcdef</ApiKey></Config>")
    assert detect.find_key(dirs=[str(tmp_path)]) == "0123456789abcdef0123456789abcdef"


def test_detect_url_behind_a_login():
    def handler(req):
        if req.url.host != "localhost":
            raise httpx.ConnectError("refused")
        if req.url.path == "/":
            return httpx.Response(302, headers={"location": "/login?returnUrl=%2F"})
        return httpx.Response(200, text="<title>Login - Prowlarr</title>" if req.url.path == "/login" else "")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert detect.find_url(client) == "http://localhost:9696"


@pytest.mark.parametrize("status,body,ok,text", [
    (200, {"appName": "Prowlarr", "version": "2.0"}, True, "Prowlarr 2.0"),
    (200, {"appName": "Sonarr", "version": "4.0"}, False, "nem Prowlarr"),
    (401, {}, False, "rossz API-kulcs"),
])
def test_detect_check(status, body, ok, text):
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))
    got_ok, msg = detect.check("http://p:9696", "key", client)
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

    r = c.post("/settings", data={"prowlarr_url": "http://p:9696", "prowlarr_key": "k1", "language": "de", "poll_minutes": "1",
                                  "min_resolution": "720"})
    assert r.headers["location"] == "/settings?saved=1"
    assert (main.cfg.prowlarr_key, main.cfg.language, main.cfg.poll_minutes, main.cfg.min_resolution) == ("k1", "de", 5, 720)
    c.post("/settings", data={"prowlarr_url": "http://p:9696", "prowlarr_key": ""})
    assert main.cfg.prowlarr_key == "k1"  # empty key field keeps the saved key
    assert "k1" not in c.get("/settings").text  # saved keys never go back to the browser
    c.post("/settings", data={"prowlarr_url": "http://p:9696",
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
    assert 'class="count"' not in c.get("/settings").text  # nothing new: no brackets
    monkeypatch.setattr(main, "followed_shows", lambda: [{"new_eps": ["S01E02", "S01E03"]}, {"new_eps": []}, {"new_eps": ["S02E01"]}])
    assert '<span class="count" title="megjelent, letölthető">(03)</span>' in c.get("/settings").text


def _app(monkeypatch, tmp_path):
    import importlib
    from fastapi.testclient import TestClient
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    return main, c


def test_a_wrong_number_saves_nothing(monkeypatch, tmp_path):
    main, c = _app(monkeypatch, tmp_path)
    r = c.post("/settings", data={"poll_minutes": "abc", "min_resolution": "720"})
    assert r.status_code == 200 and "egész szám" in r.text and main.cfg.min_resolution == 1080
    with pytest.raises(ValueError):
        config.save(main.conn, {"min_resolution": "720", "poll_minutes": "abc"})
    main.conn.commit()
    assert config.load(main.conn).min_resolution == 1080
    assert c.post("/settings", data={"poll_minutes": "1"}).status_code == 303 and main.cfg.poll_minutes == 5


def test_saving_waits_beside_the_other_requests(monkeypatch, tmp_path):
    """The settings wait for the database in a thread of their own: the server goes on answering."""
    import asyncio
    import threading
    main, _ = _app(monkeypatch, tmp_path)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://x",
                                     cookies={"balimedia_session": auth.make_token(main.session_secret)}) as c:
            main.lock.acquire()
            freed = threading.Timer(5, main.lock.release)  # only when the server is stuck
            freed.start()
            saving = asyncio.create_task(c.post("/settings", data={"min_resolution": "720"}))
            await asyncio.sleep(.2)
            css = await c.get("/static/app.css")
            stuck = not main.lock.locked()
            if not stuck:
                freed.cancel()
                main.lock.release()
            return css.status_code, stuck, (await saving).status_code
    assert asyncio.run(go()) == (200, False, 303) and main.cfg.min_resolution == 720


def test_the_pages_load_nothing_from_elsewhere(monkeypatch, tmp_path):
    import re
    main, c = _app(monkeypatch, tmp_path)
    for path in ("/settings", "/login"):
        sources = re.findall(r'<(?:script|link)[^>]*(?:src|href)="([^"?]+)', c.get(path).text)
        assert sources and all(s.startswith("/static/") and c.get(s).status_code == 200 for s in sources), sources
