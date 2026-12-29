import importlib
from types import SimpleNamespace

import httpx
import pytest

from app import config, db, media, plex

STREAMS = [{"streamType": 1, "codec": "hevc", "width": 3840, "height": 1600, "colorTrc": "smpte2084"},
           {"streamType": 2, "codec": "eac3", "languageCode": "hun", "audioChannelLayout": "5.1(side)"},
           {"streamType": 2, "codec": "dca", "languageCode": "eng", "audioChannelLayout": "5.1(side)"},
           {"streamType": 3, "codec": "srt", "languageCode": "hun"}]


def movie(key, title, ids, updated=1, **kw):
    part = {"file": f"/m/{title}.mkv", "size": 7}
    return {"ratingKey": key, "title": title, "year": 2020, "addedAt": 1798539389, "updatedAt": updated, "thumb": "/t",
            "Guid": [{"id": i} for i in ids], "Media": [{"width": 3840, "height": 1600, "videoCodec": "hevc", "Part": [part]}], **kw}


class Server:
    def __init__(self, *movies):
        self.movies, self.asked, self.claimed = list(movies), [], True

    def __call__(self, req):
        path = req.url.path
        self.asked.append(path)
        box = lambda **kw: httpx.Response(200, json={"MediaContainer": kw})
        if path == "/identity":
            return box(machineIdentifier="srv", claimed=self.claimed)
        if req.headers["X-Plex-Token"] != "good":
            return httpx.Response(401)
        if path == "/":
            return box(version="1.43.6.11212-fa660d0cd")
        if path == "/library/sections":
            return box(Directory=[{"key": "1", "type": "movie"}, {"key": "2", "type": "show"}])
        if path == "/library/sections/1/all":
            return box(Metadata=self.movies)
        if path == "/library/sections/2/all":
            return box(Metadata=[movie("9", "Sorozat", ["tvdb://77"])])
        if path.startswith("/library/metadata/"):
            keys = path.rsplit("/", 1)[1].split(",")
            return box(Metadata=[dict(m, Media=[dict(m["Media"][0], Part=[dict(m["Media"][0]["Part"][0], Stream=STREAMS)])])
                                 for m in self.movies if m["ratingKey"] in keys])
        return httpx.Response(200) if path.endswith("/refresh") else httpx.Response(404)

    def plex(self, key="good"):
        return plex.Plex("http://plex:32400", key, httpx.MockTransport(self))


def test_find_by_id_and_link():
    server = Server(movie("1", "Film", ["imdb://tt5", "tmdb://5"]))
    p = server.plex()
    assert p.find("movie", "Más cím", {"imdb": None, "tmdb": 5}) == "1" and p.find("series", "", {"tvdb": 77}) == "9"
    server.asked.clear()
    assert p.find("movie", "", {"imdb": "tt5"}) == "1" and server.asked == []  # from the kept list
    assert p.find("movie", "Film", {"tmdb": 6}) is None  # never by the name alone
    assert p.web_link("1", p.server_id(), "http://nas:32400") == "http://nas:32400/web/index.html#!/server/srv/details?key=%2Flibrary%2Fmetadata%2F1"
    assert plex.ids_of({"guid": "com.plexapp.agents.themoviedb://862?lang=hu"}) == {"tmdb": "862"}
    p.refresh()
    assert [a for a in server.asked if a.endswith("/refresh")] == ["/library/sections/1/refresh", "/library/sections/2/refresh"]


def test_movies_read_like_those_of_jellyfin():
    server = Server(movie("1", "Film", ["tmdb://5"]), movie("2", "Törölt", ["tmdb://6"], deletedAt=1), movie("3", "Házi", []))
    p = server.plex()
    got = {i["title"]: i for i in media.collection(p.movies(), "plex")}
    assert sorted(got) == ["Film", "Házi"] and got["Házi"]["ext_id"] is None
    f = got["Film"]["files"][0]
    assert (got["Film"]["ext_id"], got["Film"]["res"], got["Film"]["poster"]) == (5, 2160, "/media/poster/plex/1")
    assert (f["video"], f["audio"], f["subs"], f["size"], f["path"]) == ("H.265 · HDR10", "hun E-AC3 5.1, eng DTS 5.1", "hun", 7, "/m/Film.mkv")
    server.asked.clear()
    p.movies()
    assert not [a for a in server.asked if "metadata" in a]  # nothing changed: streams are not asked again
    server.movies[0]["updatedAt"] = 2
    p.movies()
    assert "/library/metadata/1" in server.asked


def test_check():
    server = Server()
    assert server.plex().check() == (True, "Plex 1.43.6.11212")
    assert server.plex("bad").check() == (False, "hibás kulcs")
    server.claimed = False
    assert "fiókhoz" in server.plex().check()[1]


def test_merge_shows_a_movie_once():
    item = lambda ext_id, path, added, who: {"ext_id": ext_id, "added": added, "who": who, "files": [{"path": path}]}
    a = [item(5, "/m/a", "2", "j"), item(None, "/m/x", "1", "j")]
    b = [item(5, "/m/a", "2", "p"), item(None, "/m/x", "1", "p"), item(6, "/m/b", "3", "p")]
    assert [(i["ext_id"], i["who"]) for i in media.merge([a, b])] == [(6, "p"), (5, "j"), (None, "j")]


class PlexTv:
    """plex.tv: the user approves the PIN when `approved` is set."""

    def __init__(self, servers=("srv",)):
        self.approved, self.servers, self.down = False, servers, False

    def __call__(self, req):
        assert req.url.host == "plex.tv" and req.headers["X-Plex-Client-Identifier"]
        if self.down:
            return httpx.Response(500)
        if req.method == "POST":
            return httpx.Response(201, json={"id": 7, "code": "c0de"})
        if req.url.path == "/api/v2/pins/7":
            return httpx.Response(200, json={"authToken": "ACCOUNT" if self.approved else None})
        assert req.headers["X-Plex-Token"] == "ACCOUNT"
        return httpx.Response(200, json=[{"clientIdentifier": s, "accessToken": f"token-{s}"} for s in self.servers])


def test_sign_in_gives_the_token_of_this_server():
    tv = PlexTv(("other", "srv"))
    s = plex.SignIn("me", httpx.MockTransport(tv))
    assert s.url.startswith("https://app.plex.tv/auth#?clientID=me&code=c0de&") and s.token("srv") is None
    tv.approved = True
    assert s.token("srv") == "token-srv"
    with pytest.raises(plex.PlexError):
        s.token("not mine")
    tv.down = True
    with pytest.raises(plex.PlexError) as e:
        s.token("srv")
    assert "ACCOUNT" not in str(e.value)


@pytest.fixture
def site(monkeypatch, tmp_path):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    config.save(main.conn, {"mode": "own", "prowlarr_key": "k", "tmdb_key": "t", "indexer_ids": [1], "jellyfin_key": "j"})
    main.reconfigure()
    return main, c


def test_sign_in_from_the_settings_page(site, monkeypatch):
    main, c = site
    tv, server, real, SignIn = PlexTv(), Server(), plex.Plex, plex.SignIn
    monkeypatch.setattr(main.plex, "SignIn", lambda cid: SignIn(cid, httpx.MockTransport(tv)))
    monkeypatch.setattr(main.plex, "Plex", type("P", (real,), {"__init__": lambda self, u, k, timeout=10: real.__init__(self, u, k, httpx.MockTransport(server))}))
    poll = lambda: c.post("/settings/plex/poll", data={"plex_url": "http://plex:32400/"}).text
    assert "várom" in poll()
    assert c.get("/settings/plex/login").headers["location"].startswith("https://app.plex.tv/auth")
    assert "várom" in poll() and main.cfg.plex_key == ""
    tv.approved = True
    done = poll()
    assert "bejelentkezve" in done and "token" not in done and main.cfg.plex_key == "token-srv"
    assert [p.name for p in main.players] == ["jellyfin", "plex"]

    tv.servers = ("other",)
    c.get("/settings/plex/login")
    assert "nincs ehhez a fiókhoz kötve" in poll() and main.cfg.plex_key == "token-srv"
    tv.down = True
    assert c.get("/settings/plex/login").status_code == 502 and "nem válaszol" in poll()

    page = c.get("/settings").text
    assert "5 · lejátszók" in page and "6 · fiók" in page and "token-srv" not in page
    c.post("/settings", data={"plex_url": "", "plex_key": "", "jellyfin_url": "http://j"})  # an empty address turns it off
    assert [p.name for p in main.players] == ["jellyfin"]


def test_two_players(site):
    main, c = site
    down = []

    def player(name, *ids):
        def movies():
            if name in down:
                raise RuntimeError
            return [{"Id": f"{name}{n}", "Name": f"Film {n}", "ProviderIds": {"Tmdb": str(n)}, "MediaSources": [{"Path": f"/m/{n}"}]} for n in ids]
        return SimpleNamespace(name=name, label=name, inside=f"{name}ben", url=f"http://{name}:1", movies=movies, server_id=lambda: "s",
                               find=lambda kind, title, want: "x" if want["tmdb"] in ids else None, web_link=lambda i, s, base: f"{base}/{i}")
    tids = [db.upsert_title(main.conn, "movie", {"tmdbId": n, "title": f"Film {n}"}, in_library=False) for n in (1, 2, 3)]
    status = lambda: [db.get_title(main.conn, t)["status"] for t in tids]
    main.players, a, b = [], player("jellyfin", 1, 2), player("plex", 2, 3)
    main.players = [a, b]
    down.append("plex")
    main.refresh_media()
    assert len(main._collection) == 2 and status() == ["new"] * 3  # half the answer decides nothing
    down.clear()
    main.refresh_media()
    assert len(main._collection) == 3 and status() == ["have"] * 3
    down.append("plex")
    main.refresh_media()
    assert status() == ["have"] * 3  # its last answer counts
    assert c.get(f"/titles/{tids[1]}/play").text.count("btn play") == 2
    only = c.get(f"/titles/{tids[2]}/play").text
    assert "Lejátszás a plexben" in only and only.count("btn play") == 1
