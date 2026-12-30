import json

from app import db
from app.arr import MOVIE


def test_library_only_title_has_a_page_but_stays_off_lists():
    conn = db.connect(":memory:")
    item = {"title": "Unholy Night", "year": 2026, "tmdbId": 1629109,
                              "images": [], "remotePoster": "http://p/1.jpg"}
    tid = db.upsert_title(conn, MOVIE, item, in_library=True)
    t = db.query_titles(conn, 1080, title_id=tid, language="hu")
    assert t and t[0]["poster"] == "http://p/1.jpg" and t[0]["best"] is None and t[0]["status"] == "have"
    assert db.query_titles(conn, 0) == []  # lists only show titles with a tracker release
    assert json.loads(db.get_title(conn, tid)["lookup_json"])["tmdbId"] == 1629109


def test_display_name_drops_a_repeated_year():
    assert db.display_name("The Messengers (2015)", 2015) == "The Messengers"
    assert db.display_name("Invasion (2021)", 2022) == "Invasion (2021)"  # a different year stays
    assert db.display_name("Eureka", 2006) == "Eureka" and db.display_name("Film (2015)", None) == "Film (2015)"
