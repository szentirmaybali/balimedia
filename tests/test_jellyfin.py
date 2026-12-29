import httpx

from app import config, db
from app.jellyfin import Jellyfin


def client(items_by_search, all_items, seen=None):
    def answer(req):
        if seen is not None:
            seen.append(dict(req.url.params))
        if req.url.path == "/System/Info/Public":
            return httpx.Response(200, json={"Id": "srv1"})
        if req.url.path == "/Items":
            return httpx.Response(200, json={"Items": items_by_search if "SearchTerm" in req.url.params else all_items})
        return httpx.Response(404)
    return Jellyfin("http://host.docker.internal:8096", "k", transport=httpx.MockTransport(answer))


def test_find_by_provider_id_never_by_name_alone():
    same_name = {"Id": "wrong", "Name": "The Messengers", "ProviderIds": {"Imdb": "tt0425430"}}  # the 2007 film
    right = {"Id": "right", "Name": "A hírnökök", "ProviderIds": {"Tvdb": "281472", "Imdb": "tt3513704"}}
    seen = []
    jf = client([same_name], [same_name, right], seen)
    assert jf.find("series", "The Messengers", {"imdb": "tt3513704", "tvdb": 281472}) == "right"  # found in the full list
    assert seen[0]["IncludeItemTypes"] == "Series" and seen[0]["SearchTerm"] == "The Messengers"
    assert jf.find("movie", "Nothing", {"imdb": "tt0000001"}) is None
    assert jf.web_link("right", "srv1", "http://192.168.1.10:8096") == "http://192.168.1.10:8096/web/#/details?id=right&serverId=srv1"


def test_play_button_on_the_detail_page(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    with main.lock:
        config.save(main.conn, {"prowlarr_key": "a", "radarr_key": "b", "sonarr_key": "c", "indexer_ids": [1],
                                "radarr_profile": 7, "radarr_root": "/m", "sonarr_profile": 7, "sonarr_root": "/t"})
        tid = db.upsert_title(main.conn, "movie", {"tmdbId": 5, "title": "Film", "imdbId": "tt5"}, in_library=True)
    main.reconfigure()
    r = c.get(f"/titles/{tid}/play")
    assert r.status_code == 200 and r.text == ""  # no Jellyfin key: no button
    monkeypatch.setattr(main, "players", [client([{"Id": "it9", "ProviderIds": {"Imdb": "tt5"}}], [])])
    page = c.get(f"/titles/{tid}/play", headers={"host": "nas.local:8095"}).text
    assert 'href="http://nas.local:8096/web/#/details?id=it9&amp;serverId=srv1"' in page and 'target="_blank"' in page


def test_refresh_starts_a_library_scan():
    asked = []
    j = Jellyfin("http://j", "k", httpx.MockTransport(
        lambda req: asked.append((req.method, req.url.path)) or httpx.Response(204)))
    j.refresh()
    assert asked == [("POST", "/Library/Refresh")]
