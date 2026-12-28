import json

import httpx

from app import grab, seasons
from app.arr import SERIES, Library, same_series


def test_same_series():
    assert same_series("Eureka.S04.1080p.HUN", "Eureka", 2006, None)
    assert same_series("Invasion.2021.S02E01.1080p", "Invasion (2021)", 2021, None)
    assert same_series("Lawmen.Bass.Reeves.S01.1080p", "Lawmen: Bass Reeves", 2023, None)
    assert not same_series("Eureka.Seven.S01.720p", "Eureka", 2006, None)
    assert not same_series("Eureka.2006.1080p.BluRay", "Eureka", 2006, None)  # no season → not a series release
    assert same_series("Whatever.S01.1080p", "Eureka", 2006, "tt0796264", 796264)  # same IMDb id


def rel(name, indexer="TrackerB"):
    return {"title": name, "indexer": indexer, "imdbId": 0}


def test_availability_merges_trackers_and_library():
    found = [rel("Eureka.S01.1080p.HUN-X"), rel("Eureka.S02E01.1080p.HUN-X", "TrackerA"),
             rel("Eureka.S02E02.720p.HUN-X"), rel("Eureka.S02E03.1080p-ENG"), rel("Other.S01.1080p.HUN")]
    lib_eps = [{"seasonNumber": 2, "episodeNumber": n, "hasFile": n == 4, "queued": n == 5} for n in (1, 2, 3, 4, 5)]
    view = seasons.availability(found, {"title": "Eureka", "year": 2006}, 1080, "hu", "", lib_eps)
    s1, s2 = view
    assert s1["season"] == 1 and s1["pack_trackers"] == ["TrackerB"] and s1["offered"]
    states = {e["n"]: e["state"] for e in s2["eps"]}
    assert states == {1: "get", 2: "none", 3: "none", 4: "have", 5: "queued"}  # 720p / English filtered out
    assert s2["eps"][0]["trackers"] == ["TrackerA"] and s2["have"] == 1 and s2["total"] == 5


def test_pack_offers_per_tracker():
    found = [dict(rel("Eureka.S01.1080p.HUN-A"), seeders=81), dict(rel("Eureka.S01.2160p.HUN-B"), seeders=3),
             dict(rel("Eureka.S01.COMPLETE.1080p.HUN-C", "TrackerA"), seeders=6)]
    (s1,) = seasons.availability(found, {"title": "Eureka"}, 1080, "hu", "", None)
    assert s1["pack_offers"] == [{"tracker": "TrackerA", "res": 1080, "seeders": 6},
                                 {"tracker": "TrackerB", "res": 2160, "seeders": 81}]


def test_availability_tracker_filter():
    found = [rel("Eureka.S01.1080p.HUN-X"), rel("Eureka.S02E01.1080p.HUN-X", "TrackerA")]
    view = seasons.availability(found, {"title": "Eureka"}, 1080, "hu", "TrackerA", None)
    s1, s2 = view  # season 1 is only on TrackerB: listed dimmed, nothing to download from it here
    assert (s1["season"], s1["offered"], s1["elsewhere"], s1["pack_trackers"]) == (1, False, ["TrackerB"], [])
    assert (s2["season"], s2["offered"], s2["elsewhere"]) == (2, True, [])
    assert [s["elsewhere"] for s in seasons.availability(found, {"title": "Eureka"}, 1080, "hu", "", None)] == [[], []]


def test_request_selection_monitors_and_grabs_only_selection():
    calls = []
    episodes = [{"id": s * 10 + n, "seasonNumber": s, "episodeNumber": n} for s in (1, 2) for n in (1, 2, 3)]

    def r(guid, weight, season, eps, full=False, indexer="TrackerB"):
        return {"guid": guid, "indexerId": 1, "indexer": f"{indexer} (Prowlarr)", "releaseWeight": weight,
                "approved": True, "title": guid, "mappedSeasonNumber": season,
                "mappedEpisodeNumbers": eps, "fullSeason": full}

    search = {1: [r("s1pack", 0, 1, [1, 2, 3], True)],
              2: [r("s2pack", 0, 2, [1, 2, 3], True), r("s2e2", 1, 2, [2]), r("s2e3", 2, 2, [3]),
                  r("s2e2b", 3, 2, [2])]}

    def handler(req):
        p = req.url.path
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, p, body))
        if p == "/api/v3/series" and req.method == "GET":
            return httpx.Response(200, json=[])  # not in the library yet
        if p == "/api/v3/series" and req.method == "POST":
            return httpx.Response(201, json={"id": 7})
        if p == "/api/v3/episode":
            return httpx.Response(200, json=episodes)
        if p == "/api/v3/series/7":
            if req.method == "GET":
                return httpx.Response(200, json={"id": 7, "seasons": [{"seasonNumber": 1, "monitored": False},
                                                                       {"seasonNumber": 2, "monitored": False}]})
            return httpx.Response(202, json=body)
        if p == "/api/v3/episode/monitor":
            return httpx.Response(202, json=[])
        if p == "/api/v3/release" and req.method == "GET":
            return httpx.Response(200, json=search[int(req.url.params["seasonNumber"])])
        if p == "/api/v3/release":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    lib = Library(SERIES, "http://s", "k", httpx.MockTransport(handler))
    title = {"ext_id": 99, "lookup_json": json.dumps({"title": "Eureka", "tvdbId": 99})}
    picks = grab.request_selection(lib, title, "", {1}, {"S02E02", "S02E03"}, 7, "/tv", sleep=lambda s: None)

    assert [p["guid"] for p in picks] == ["s1pack", "s2e2", "s2e3"]  # no S2 pack for single episodes
    added = next(b for m, p, b in calls if m == "POST" and p == "/api/v3/series")
    assert added["addOptions"] == {"searchForMissingEpisodes": False, "monitor": "none"}
    put_series = next(b for m, p, b in calls if m == "PUT" and p == "/api/v3/series/7")
    assert [s["monitored"] for s in put_series["seasons"]] == [True, False]
    monitored = next(b for m, p, b in calls if p == "/api/v3/episode/monitor")
    assert sorted(monitored["episodeIds"]) == [11, 12, 13, 22, 23]  # season 1 + S02E02, S02E03
    grabbed = [b["guid"] for m, p, b in calls if m == "POST" and p == "/api/v3/release"]
    assert grabbed == ["s1pack", "s2e2", "s2e3"]


def test_monitor_single_episodes_turns_series_on():
    """Only episodes chosen: the series gets monitored (else Sonarr ignores them), its seasons stay off."""
    puts = []

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json={"id": 5, "monitored": False,
                                             "seasons": [{"seasonNumber": 1, "monitored": False}]})
        puts.append((req.url.path, json.loads(req.content)))
        return httpx.Response(202, json={})

    Library(SERIES, "http://s", "k", httpx.MockTransport(handler)).monitor(5, set(), [11, 12])
    series = dict(puts)["/api/v3/series/5"]
    assert series["monitored"] is True and series["seasons"][0]["monitored"] is False
    assert dict(puts)["/api/v3/episode/monitor"] == {"episodeIds": [11, 12], "monitored": True}


def test_search_seasons_one_query_each_without_duplicates():
    from app.arr import Prowlarr
    asked = []

    def handler(req):
        q = req.url.params["query"]
        asked.append(q)
        both = {"guid": "pack-1-2", "title": "Eureka.S01-S02.1080p.HUN"}
        return httpx.Response(200, json=[{"guid": f"g-{q}", "title": q}, both])

    p = Prowlarr("http://p", "k", transport=httpx.MockTransport(handler))
    found = p.search_seasons("Eureka", [2, 1, 3], [1])
    assert sorted(asked) == ["Eureka S01", "Eureka S02", "Eureka S03"]
    assert sorted(r["guid"] for r in found) == ["g-Eureka S01", "g-Eureka S02", "g-Eureka S03", "pack-1-2"]
    assert [r["guid"] for r in p.search_seasons("Eureka", [], [1])] == ["g-Eureka", "pack-1-2"]  # no season list


def test_series_request_only_opens_the_picker(monkeypatch, tmp_path):
    from app import config, db
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    import importlib
    import app.main as main
    main = importlib.reload(main)
    from fastapi.testclient import TestClient
    config.save(main.conn, {"prowlarr_key": "a", "radarr_key": "b", "sonarr_key": "c", "indexer_ids": [1],
                            "radarr_profile": 7, "radarr_root": "/m", "sonarr_profile": 7, "sonarr_root": "/t"})
    main.reconfigure()
    tid = db.upsert_title(main.conn, SERIES, {"tvdbId": 5, "title": "Eureka", "seasons": []}, in_library=False)
    main.conn.commit()
    c = TestClient(main.app, follow_redirects=False)
    c.post("/login", data={"username": "bali", "password": "jelszo-123", "password2": "jelszo-123"})
    r = c.post(f"/titles/{tid}/request", headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"] == f"/title/{tid}#seasons"
    assert db.get_title(main.conn, tid)["status"] == "new"  # nothing added, nothing downloaded


def test_request_selection_pushes_our_release_when_sonarr_cannot_see_the_season():
    pushed = []

    def handler(req):
        p, body = req.url.path, json.loads(req.content) if req.content else None
        if p == "/api/v3/series" and req.method == "GET":
            return httpx.Response(200, json=[{"id": 7}])
        if p == "/api/v3/episode":
            return httpx.Response(200, json=[{"id": 11, "seasonNumber": 1, "episodeNumber": 1}])
        if p == "/api/v3/series/7":
            return httpx.Response(200, json={"id": 7, "seasons": [{"seasonNumber": 1, "monitored": False}]})
        if p == "/api/v3/episode/monitor":
            return httpx.Response(202, json=[])
        if p == "/api/v3/release":  # Sonarr's own season search only sees the newest season
            return httpx.Response(200, json=[{"guid": "s6e1", "approved": False, "indexer": "TrackerA (Prowlarr)",
                                              "mappedSeasonNumber": 6, "releaseWeight": 0}])
        if p == "/api/v3/indexer":
            return httpx.Response(200, json=[{"id": 3, "name": "TrackerA (Prowlarr)",
                                              "fields": [{"name": "baseUrl", "value": "http://prowlarr:9696/1/"}]}])
        if p == "/api/v3/release/push":
            pushed.append(body)
            ok = "2160p" not in body["title"]  # say Sonarr rejects the first candidate
            return httpx.Response(200, json=[{"title": body["title"], "approved": ok}])
        raise AssertionError(p)

    lib = Library(SERIES, "http://s", "k", httpx.MockTransport(handler))
    found = [{"title": t, "indexer": "TrackerA", "imdbId": 0, "seeders": sd, "downloadUrl": f"http://p/{t}",
              "protocol": "usenet", "publishDate": "2026-01-01T00:00:00Z"}
             for t, sd in (("Eureka.S01.1080p.HUN-A", 5), ("Eureka.S01.2160p.HUN-B", 1), ("Eureka.S01.1080p.HUN-C", 50),
                           ("Eureka.S01.720p.HUN-D", 99))]
    title = {"title": "Eureka", "ext_id": 5, "lookup_json": "{}"}
    picks = grab.request_selection(lib, title, "TrackerA", {1}, set(), 7, "/tv", sleep=lambda s: None,
                                   fallback=lambda code: seasons.candidates(found, title, 1080, "hu", "TrackerA", code))
    assert [b["title"] for b in pushed] == ["Eureka.S01.2160p.HUN-B", "Eureka.S01.1080p.HUN-C"]  # best first, stop at ok
    assert pushed[0]["indexer"] == "TrackerA (Prowlarr)" and pushed[0]["indexerId"] == 3
    assert pushed[0]["downloadUrl"] == "http://prowlarr:9696/Eureka.S01.2160p.HUN-B"  # Sonarr's address of Prowlarr
    assert [p["title"] for p in picks] == ["Eureka.S01.1080p.HUN-C"]


def test_stored_nfo_resolution_beats_the_name():
    # names say UHD and 1080p, the stored NFOs say 1080p and 720p
    found = [dict(rel("Eureka.S01.UHD.BluRay.HUN-X"), nfo_res=1080), dict(rel("Eureka.S02.1080p.HUN-X"), nfo_res=720)]
    (s1,) = seasons.availability(found, {"title": "Eureka"}, 1080, "hu", "", None)  # S02: 720p by its NFO, dropped
    assert s1["season"] == 1 and s1["pack_offers"][0]["res"] == 1080 and s1["offered"]
    assert seasons.res_of(rel("Eureka.S01.2160p.HUN-X")) == 2160  # no NFO stored: the name decides
