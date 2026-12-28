import json

import httpx

from app import db, library
from app.arr import MOVIE, SERIES, Library

FILE = {"size": 6284561796, "sceneName": "Unholy.Night.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264.HuN-No1",
        "dateAdded": "2026-12-17T16:51:00Z", "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
        "mediaInfo": {"videoCodec": "h264", "videoDynamicRangeType": "", "audioCodec": "AC3", "audioChannels": 5.1,
                      "audioLanguages": "hun/eng", "subtitles": "hun/eng/eng"}}


def test_file_info():
    f = library.file_info(FILE)
    assert f == {"quality": "WEBDL-1080p", "res": 1080, "size": 6284561796, "video": "H.264 · SDR",
                 "audio": "AC3 5.1 · hun, eng", "subs": "hun, eng", "release": FILE["sceneName"], "added": "2026-12-17"}
    assert library.file_info({})["video"] == ""  # no media info yet


def lib(kind, routes):
    return Library(kind, "http://x", "k", httpx.MockTransport(lambda req: httpx.Response(200, json=routes[req.url.path])))


def test_details_movie_and_series():
    profiles = [{"id": 5, "name": "Ultra-HD"}]
    movie = {"id": 70, "monitored": True, "path": "/m/Unholy Night (2026)", "qualityProfileId": 5,
             "titleSlug": "unholy-night", "added": "2026-12-17T10:00:00Z", "movieFile": FILE}
    d = library.details(lib(MOVIE, {"/api/v3/movie": [movie], "/api/v3/qualityprofile": profiles}), 1)
    assert (d["profile"], d["arr_id"], d["file"]["quality"], d["slug"]) == ("Ultra-HD", 70, "WEBDL-1080p", "unholy-night")

    series = {"id": 9, "monitored": True, "path": "/tv/X", "qualityProfileId": 5, "titleSlug": "x",
              "statistics": {"episodeFileCount": 2, "episodeCount": 10},
              "seasons": [{"seasonNumber": 0, "statistics": {}},
                          {"seasonNumber": 1, "monitored": False,
                           "statistics": {"episodeFileCount": 2, "totalEpisodeCount": 10, "sizeOnDisk": 3e9}}]}
    d = library.details(lib(SERIES, {"/api/v3/series": [series], "/api/v3/qualityprofile": profiles,
                                     "/api/v3/episodefile": [FILE, dict(FILE, size=1)]}), 1)
    assert d["summary"]["have"] == 2 and d["summary"]["size"] == 6284561797
    assert d["summary"]["qualities"] == ["WEBDL-1080p"] and d["summary"]["audio"] == ["AC3 5.1 · hun, eng"]
    assert d["seasons"] == [{"season": 1, "monitored": False, "have": 2, "total": 10, "size": 3e9}]  # specials left out

    assert library.details(lib(MOVIE, {"/api/v3/movie": []}), 1) is None


def test_library_only_title_has_a_page_but_stays_off_lists():
    conn = db.connect(":memory:")
    item = library.as_lookup({"title": "Unholy Night", "year": 2026, "tmdbId": 1629109,
                              "images": [{"coverType": "poster", "remoteUrl": "http://p/1.jpg"}]})
    tid = db.upsert_title(conn, MOVIE, item, in_library=True)
    t = db.query_titles(conn, 1080, title_id=tid, language="hu")
    assert t and t[0]["poster"] == "http://p/1.jpg" and t[0]["best"] is None and t[0]["status"] == "have"
    assert db.query_titles(conn, 0) == []  # lists only show titles with a tracker release
    assert json.loads(db.get_title(conn, tid)["lookup_json"])["tmdbId"] == 1629109


def test_display_name_drops_a_repeated_year():
    assert db.display_name("The Messengers (2015)", 2015) == "The Messengers"
    assert db.display_name("Invasion (2021)", 2022) == "Invasion (2021)"  # a different year stays
    assert db.display_name("Eureka", 2006) == "Eureka" and db.display_name("Film (2015)", None) == "Film (2015)"
