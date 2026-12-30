from datetime import date, timedelta

from app import config, db
from tests import test_show_page
from tests.test_show_download import BIG, FILES, PACK, with_client
from tests.test_show_import import start  # noqa: F401
from tests.test_show_page import rel

E = [f"Tulsa.King.S04E0{n}.1080p.HUN-X" for n in (1, 2, 3, 4)]
FILES |= {n: [] for n in E}
DAY = lambda n: (date.today() + timedelta(days=n)).isoformat()


def follow(monkeypatch, tmp_path, *names, aired=(-9, -2, 0, 5), since=-3, **kw):
    """Tulsa King, followed for 3 days; its episodes air on these days."""
    monkeypatch.setattr(test_show_page, "EPS", [("x", f"Title {n}", DAY(d)) for n, d in enumerate(aired, 1)])
    main, c, server, tid = with_client(monkeypatch, tmp_path, *names, **kw)
    assert "Most nem tölt le semmit" in c.get(f"/title/{tid}").text
    c.post(f"/titles/{tid}/follow", data={"on": 1})
    main.conn.execute("UPDATE titles SET followed = ?", (DAY(since),))
    return main, c, server, tid


def test_only_what_aired_since(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, *E)
    assert main.due_episodes(main._own_show(tid)) == ["S04E02", "S04E03"]
    assert main.check_followed() == 2 and sorted(server.on()) == [E[1] + ".mkv", E[2] + ".mkv"]
    assert main.check_followed() == 0 and len(server.items) == 2
    first = next(iter(server.items))
    server.items.pop(first)  # the user takes one away: it must not come back by itself
    main.sync_downloads()
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    assert main.check_followed() == 0 and len(server.items) == 1
    n = 2 if first == main.qbit.contents(main.qbit.fetch_release("http://p/" + E[1]))[0] else 3
    assert "Elküldve" in c.post(f"/titles/{tid}/show/4", data={"ep": n}).text and len(server.items) == 2  # but it can be asked for


def test_the_finale_out_of_the_pack(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, E[1], PACK)
    assert main.check_followed() == 2
    assert server.on() == {E[1] + ".mkv": [E[1] + ".mkv"], FILES[PACK][0]: ["Tulsa.King.S04E03.1080p.mkv"]}


def test_a_translation_that_comes_months_later(monkeypatch, tmp_path):
    """The season ended before it was followed; its last translated episode only comes now, and only in the season pack."""
    main, c, server, tid = follow(monkeypatch, tmp_path, PACK, aired=(-70, -70, -60, 5))
    main._collection = [{"kind": "series", "ext_id": 153312, "eps": {"S04E01": 1080}, "files": []}]
    due = lambda: main.due_episodes(main._own_show(tid))
    offered = lambda name, day, guid: db.add_release(main.conn, dict(rel(name), guid=guid, publishDate=day), tid)
    assert due() == []  # nowhere yet
    offered(PACK, DAY(-1) + "T08:00:00Z", PACK + "TrackerA")
    offered(E[1], DAY(-40) + "T08:00:00Z", "old")
    assert due() == ["S04E03"]  # the second could be had before it was followed: that one is the user's to pick
    main._collection[0]["eps"] = {"S04E03": 1080}
    assert due() == []  # nothing follows what is there
    main._collection = []
    assert due() == []  # nothing of it is there: it is not going on from anywhere
    main._collection = [{"kind": "series", "ext_id": 153312, "eps": {"S04E01": 1080, "S04E02": 1080}, "files": []}]
    assert main.check_followed() == 1 and server.on() == {FILES[PACK][0]: ["Tulsa.King.S04E03.1080p.mkv"]}
    assert main.check_followed() == 0 and len(server.items) == 1


def test_switched_off_it_only_tells(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, *E)
    assert "Automatikus letöltés: ki" in c.post(f"/titles/{tid}/follow", data={"auto": 0}).text
    assert db.get_title(main.conn, tid)["followed"] == DAY(-3)  # since then, as before
    assert main.check_followed() == 0 and server.items == {}
    page = c.get("/requests").text
    assert "Letölthető új részek" in page and page.count(f'id="t{tid}"') == 1  # not once more among the followed ones
    assert "S04E02 +1" in page and "(02)" in page and 'href="/episodes"' not in page and "Új részek</h2>" in c.get("/").text
    assert "megjelent:" in c.get(f"/titles/{tid}/actions").text
    c.post(f"/titles/{tid}/episodes")
    assert len(server.items) == 2 and "Letölthető új részek" not in c.get("/requests").text


def test_an_older_episode_that_appears_now_is_offered(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, E[0])
    r = rel(E[0], publishDate=DAY(0) + "T00:00:00Z")
    r["guid"] = "feed"
    db.add_release(main.conn, r, tid)
    assert main.check_followed() == 0 and server.items == {}  # aired before it was followed: not by itself
    assert "S04E01" in c.get("/requests").text


def test_searches_are_spaced_out(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, "Tulsa.King.S04E02.720p.HUN-X")
    FILES["Tulsa.King.S04E02.720p.HUN-X"] = []
    asked = []
    real = main.search_show
    monkeypatch.setattr(main, "search_show", lambda *a, **kw: asked.append(a[1]) or real(*a, **kw))
    main.check_followed(), main.check_followed()
    assert asked == [4] and server.items == {}  # nothing fits: next time in 6 hours
    db.add_release(main.conn, dict(rel("Tulsa.King.S04E03.1080p.HUN-Z"), guid="new"), tid)  # unless something fitting comes up
    main.check_followed()
    assert asked == [4, 4]
    c.post(f"/titles/{tid}/hidden")
    main.conn.execute("UPDATE titles SET wait_checked = NULL")
    main.check_followed()
    assert asked == [4, 4]


def test_arrived_and_stays_followed(monkeypatch, tmp_path):
    main, c, server, tid, finish, tree = start(monkeypatch, tmp_path, PACK)
    c.post(f"/titles/{tid}/show/4", data={"ep": 1})
    finish(FILES[PACK][0], all_done=True)
    page = c.get("/requests").text
    assert "Nemrég érkezett" in page and "S04E01 · 1080p" in page


def test_a_dead_tmdb_does_not_stop_the_poll(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, *E)
    main.libs["series"]._pages.clear()
    monkeypatch.setattr(main.libs["series"], "_get", lambda *a, **kw: (_ for _ in ()).throw(main.movies.TmdbError("TMDB: HTTP 500")))
    assert main.check_followed() == 0 and server.items == {}


def test_a_running_series_stays_awaited_and_the_library_is_split(monkeypatch, tmp_path):
    main, c, server, tid = follow(monkeypatch, tmp_path, *E)
    nxt = DAY(3)
    state = lambda status, day: main.conn.execute("UPDATE titles SET status = 'have', tv_status = ?, tv_next = ?", (status, day))
    state("Returning Series", nxt)
    page = c.get("/requests").text
    assert "Tulsa King" in page and main.db.hu_date(nxt)[6:] in page
    state("Returning Series", "2020-01-01")  # not asked again since
    assert "Tulsa King" in c.get("/requests").text and "A következő rész vetítése" not in c.get("/requests").text
    state("Ended", None)
    assert "Tulsa King" not in c.get("/requests").text
    main.conn.execute("UPDATE titles SET status = 'new'")
    assert "Tulsa King" in c.get("/requests").text  # followed, and nothing of it is there yet
    item = lambda kind, title: {"kind": kind, "ext_id": None, "title": title, "year": 2020, "added": "", "res": 1080, "poster": None,
                                "trackers": [], "files": [], "eps_have": 1, "eps_total": None}
    main._collection, main._media_seen = [item("series", "Sorozat A"), item("movie", "Film A"), item("series", "Sorozat B")], True
    page = c.get("/media").text
    assert page.index('id="filmek"') < page.index("Film A") < page.index('id="sorozatok"') < page.index("Sorozat A")
    assert 'class="on">mind<' in page and "filmek · 1" in page and "sorozatok · 2" in page
    page = c.get("/media?kind=series").text
    assert 'class="on">sorozatok · 2<' in page and "Sorozat A" in page and "Film A" not in page
    home = c.get("/").text
    assert home.index("Saját filmek") < home.index("Film A") < home.index("Saját sorozatok") < home.index("Sorozat A")


def test_a_series_with_its_own_language_and_quality(monkeypatch, tmp_path):
    english = "Tulsa.King.S04E02.2160p-X"
    monkeypatch.setitem(FILES, english, [])
    main, c, server, tid = follow(monkeypatch, tmp_path, english)
    config.save(main.conn, {"language": "hu"})
    main.cfg = config.load(main.conn)
    assert main.check_followed() == 0 and not server.items  # Hungarian only
    assert 'class="low"' in c.get(f"/titles/{tid}/show/4").text
    r = c.post(f"/titles/{tid}/wish", data={"lang": "any", "res": "2160"})
    assert r.headers["HX-Refresh"] == "true"
    page = c.get(f"/title/{tid}").text
    assert "2160p+ · bármely nyelv" in page and '<option value="any" selected>' in page and '<option value="2160" selected>' in page and "alap (magyar)" in page
    assert 'class="low"' not in c.get(f"/titles/{tid}/show/4").text
    assert main.check_followed() == 1 and len(server.items) == 1  # searched again at once
    c.post(f"/titles/{tid}/wish", data={"lang": "default", "res": "default"})
    row = db.get_title(main.conn, tid)
    assert (row["want_res"], row["want_lang"]) == (None, None)
    assert [c.post(f"/titles/{tid}/wish", data=d).status_code for d in ({"res": "999"}, {"lang": "xx"})] == [400, 400]
    assert c.post("/titles/99999/wish", data={}).status_code == 404
