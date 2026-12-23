"""Offline tests: a tiny fake web stands in for every source."""
import contextlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cratedig as c

BUNNY, DUA, PALMIERI, JOI = "id-bunny", "id-dua", "id-palmieri", "id-joi"


def play(artist, song, ids=(), show=1, **kw):
    return {"play_type": "trackplay", "artist": artist, "song": song, "artist_ids": list(ids),
            "show": show, "airdate": "2024-01-01T10:00:00-08:00", "recording_id": None,
            "release_date": "1984-01-01", "comment": "", **kw}


SET = [play("Joi", "Dark Eyed Lady", [JOI]), play("Dua Lipa", "Levitating", [DUA]),
       play("Bad Bunny", "Una velita", [BUNNY]), play("Eddie Palmieri", "Bajo con tumbao", [PALMIERI])]
ARTICLE = ('<p>If you like Bad Bunny, read on</p><div data-player-infos="' + json.dumps([{
    "featured_track_number": 2, "tralbum_url": "https://x.bandcamp.com/album/y", "band_name": "Daga",
    "tracklist": [{"track_number": 1, "track_title": "Uno", "artist": "Daga"},
                  {"track_number": 2, "track_title": "Dos", "artist": "Daga"}]}]).replace('"', "&quot;") + '"></div>')
FEED = ("<rss><channel><item><title>Best</title><link>https://daily.bandcamp.com/a</link>"
        "<category>Lists</category></item></channel></rss>")


class Web:
    """`down` holds the substrings of the urls that fail."""
    host = "Ashley"

    def __init__(self, *down):
        self.down, self.calls = down, []

    def __call__(self, url, body=None, timeout=0):
        self.calls.append(url)
        if any(d in url for d in self.down):
            raise urllib.error.URLError("down")
        if "plays/?limit" in url:
            return json.dumps({"results": [SET[2]] if "Bad+Bunny" in url else []})
        if "show_ids" in url:
            return json.dumps({"results": SET[::-1]})
        if "/shows/" in url:
            return json.dumps({"host_names": [self.host], "program_name": "El Sonido"})
        if "similar-artists" in url and body is None:
            return json.dumps([{"artist_mbid": DUA, "name": "Dua Lipa"}])
        if url.startswith(c.LABS):
            return "[]"
        if url == c.BANDCAMP_FEED:
            return FEED
        if "daily.bandcamp" in url:
            return ARTICLE
        if "/recording?" in url:
            rel = {"type": "samples material", "direction": "forward", "recording": {
                "id": "r1", "title": "El Watusi", "artist-credit": [
                    {"name": "Ray Barretto", "joinphrase": "", "artist": {"id": "id-ray"}}]}}
            return json.dumps({"recording-count": 1, "recordings": [{"title": "Tema", "relations": [rel]}]})
        return json.dumps({"relations": [], "artists": []})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = c.open_db(os.path.join(self.dir.name, "t.db"))
        self.addCleanup(self.db.close)
        c.add_artist(self.db, "Bad Bunny", "seed")

    def net(self, *down):
        self.web = Web(*down)
        return c.Net(self.db, self.web, sleep=lambda s: None)

    def dig(self, *down, seed=1):
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            return c.dig(self.db, self.net(*down), random.Random(seed))

    def names(self, *down):
        return {x.best.artist for x in self.dig(*down)}

    def run_cli(self, *argv, down=()):
        out = io.StringIO()
        net = self.net(*down)
        with mock.patch.object(c, "Net", lambda db: net), mock.patch.object(c, "open_db", lambda p: self.db), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            c.main(list(argv))
        return out.getvalue()

    def add_pick(self, guide, verdict, route="dj", zone="lejos", artist="X"):
        self.db.execute("INSERT INTO pick (day,artist,title,route,guide,seed,zone,verdict) "
                        "VALUES ('2000-01-01',?,'t',?,?,'s',?,?)", (artist, route, guide, zone, verdict))


class Names(unittest.TestCase):
    def test_credits(self):
        self.assertIn("rosalia", c.credit_keys("ROSALÍA"))
        self.assertIn("badbunny", c.credit_keys("Cardi B feat. Bad Bunny & J Balvin"))
        self.assertIn("natosywaor", c.credit_keys("Natos y Waor feat. Costa"))
        self.assertNotIn("costa", c.credit_keys("Costa Rica All Stars"))


class Discovery(Base):
    def test_the_crowd_is_a_veto_not_a_source(self):
        # Dua Lipa was played right next to Bad Bunny: strong evidence, still out.
        self.assertEqual(self.names(), {"Eddie Palmieri", "Joi", "Ray Barretto", "Daga"})

    def test_what_you_know_never_comes_back(self):
        c.add_artist(self.db, "eddie PALMIERI", "known")
        self.add_pick("dj:Ashley", None, artist="Joi")
        self.assertEqual(self.names(), {"Ray Barretto", "Daga"})

    def test_explanation_is_the_real_path(self):
        why = {x.best.artist: x.best.why for x in self.dig()}
        self.assertIn("justo después de «Una velita» de Bad Bunny", why["Eddie Palmieri"])
        self.assertIn("2 temas antes de", why["Joi"])
        self.assertIn("Bad Bunny la sampleó en «Tema»", why["Ray Barretto"])
        self.assertIn("también cita a Bad Bunny", why["Daga"])

    def test_unknowns_are_not_taken_for_data(self):
        self.assertIsNone(c._year("1950-01-01"))
        self.assertEqual(c._year("1951-05-02"), 1951)
        with mock.patch.object(Web, "host", "Guest DJ"):
            guides = {x.best.guide for x in self.dig() if x.best.route == "dj"}
        self.assertEqual(guides, {"dj:El Sonido"})

    def test_bandcamp_uses_featured_track_and_real_link(self):
        lead = next(x.best for x in self.dig() if x.best.artist == "Daga")
        self.assertEqual((lead.title, lead.url), ("Dos", "https://x.bandcamp.com/album/y"))

    def test_one_night_is_one_proof(self):
        def lead(source, w=0.3):
            return c.Lead("A", "t", "dj", "g", "s", source, w, source)
        same = c.merge([lead("n1"), lead("n1"), lead("n1", 0.34)], set())["a"]
        two = c.merge([lead("n1"), lead("n2")], set())["a"]
        self.assertAlmostEqual(same.evidence, 0.34)
        self.assertAlmostEqual(two.evidence, 0.51)


class Outages(Base):
    def test_any_source_can_be_down(self):
        self.assertEqual(self.names("musicbrainz"), {"Eddie Palmieri", "Joi", "Daga"})
        self.assertIn("musicbrainz.org no responde bien", self.err.getvalue())

    def test_without_kexp(self):
        self.db.execute("UPDATE artist SET mbid=?", (BUNNY,))
        self.assertEqual(self.names("kexp"), {"Ray Barretto", "Daga"})

    def test_missing_veto_is_announced(self):
        self.assertIn("Dua Lipa", self.names("labs"))
        self.assertIn("no sé qué es lo obvio alrededor de Bad Bunny", self.err.getvalue())

    def test_stale_veto_beats_no_veto(self):
        self.dig()
        self.db.execute("UPDATE http SET ts = ts - ?", (400 * c.DAY,))
        self.assertNotIn("Dua Lipa", self.names("labs"))


class Learning(Base):
    def test_only_new_and_liked_builds_trust(self):
        for _ in range(8):
            self.add_pick("dj:Good", "flipa")
            self.add_pick("dj:Bad", "no")
            self.add_pick("dj:Old", "conocida")
        t = c.Trust(self.db, None)
        self.assertGreater(t.guide("dj", "dj:Good"), 0.7)
        self.assertLess(t.guide("dj", "dj:Bad"), 0.3)
        self.assertLess(t.guide("dj", "dj:Old"), 0.3)

    def test_one_vote_is_not_a_verdict(self):
        self.add_pick("dj:New", "no")
        self.assertGreater(c.Trust(self.db, None).guide("dj", "dj:New"), 0.3)

    def test_loved_artists_become_seeds_and_can_be_undone(self):
        self.run_cli("hoy")
        name = self.db.execute("SELECT artist FROM pick").fetchone()[0]
        role = lambda: self.db.execute("SELECT role FROM artist WHERE key=?", (c.norm(name),)).fetchone()
        self.run_cli("voto", "flipa")
        self.assertEqual(role(), ("liked",))
        self.run_cli("voto", "no")
        self.assertIsNone(role())

    def test_same_country_loses_ground(self):
        a, b = c.Candidate(country="JP"), c.Candidate(country="ML")
        for cand, name in ((a, "a"), (b, "b")):
            cand.leads.append(c.Lead(name, "t", "dj", "g", "s", "w", 0.3, "n"))
        for _ in range(3):
            self.db.execute("INSERT INTO pick (day,artist,title,route,guide,seed,country) "
                            "VALUES ('2000-01-01','x','t','sample','g2','z','JP')")
        with mock.patch.object(c, "enrich"):
            ranked = c.rank(self.db, None, {"a": a, "b": b}, set(), random.Random(0))
        self.assertEqual([x.best.artist for x in ranked], ["b", "a"])


class Cli(Base):
    def test_same_song_all_day_until_asked_for_another(self):
        first = self.run_cli("hoy").splitlines()[0]
        self.assertEqual(self.run_cli().splitlines()[0], first)
        self.assertNotEqual(self.run_cli("--otra").splitlines()[0], first)

    def test_failed_telegram_does_not_burn_the_song(self):
        env = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "7"}
        sent = []
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(c, "telegram", side_effect=urllib.error.URLError("x")):
                self.assertRaises(SystemExit, self.run_cli, "--telegram")
            with mock.patch.object(c, "telegram", lambda m, p: sent.append(p) or {}):
                self.run_cli("--telegram")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM pick").fetchone(), (1,))
        self.assertEqual(len(sent), 1)

    def test_telegram_without_token_stops_before_digging(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertRaises(SystemExit, self.run_cli, "--telegram")
        self.assertEqual(self.web.calls, [])

    def test_telegram_votes_only_from_your_chat(self):
        self.add_pick("dj:A", None, artist="Joi")
        def press(uid, chat, verdict):
            return {"update_id": uid, "callback_query": {
                "id": "q", "data": f"v:1:{verdict}", "message": {"chat": {"id": chat}}}}
        updates = {"result": [press(5, 7, "flipa"), press(6, 666, "no")]}
        with mock.patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "7"}), \
                mock.patch.object(c, "telegram", lambda m, p: updates if m == "getUpdates" else {}):
            self.assertEqual(c.pull_votes(self.db), 1)
        self.assertEqual(self.db.execute("SELECT verdict FROM pick").fetchone(), ("flipa",))
        self.assertEqual(self.db.execute("SELECT value FROM meta").fetchone(), ("7",))


class Import(Base):
    def test_spotify_export(self):
        ext = [{"ts": "2026-05-01T00:00:00Z", "ms_played": 200000,
                "master_metadata_album_artist_name": "SFDK"}] * 5
        ext += [{"ts": "2019-01-01T00:00:00Z", "ms_played": 200000,
                 "master_metadata_album_artist_name": "Muse"}] * 9
        ext += [{"ts": "2026-05-01T00:00:00Z", "ms_played": 900, "master_metadata_album_artist_name": "Skip"}] * 9
        ext += [{"ts": "2026-05-01T00:00:00Z", "ms_played": 90000, "master_metadata_album_artist_name": None}]
        basic = [{"endTime": "2026-05-01 10:00", "artistName": "Morad", "msPlayed": 99999}] * 3
        path = os.path.join(self.dir.name, "s.zip")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("d/Streaming_History_Audio_2026.json", json.dumps(ext))
            z.writestr("d/StreamingHistory_music_0.json", json.dumps(basic))
            z.writestr("d/Streaming_History_Video_2026.json", "[]")
        self.run_cli("importar", path)
        roles = dict(self.db.execute("SELECT name, role FROM artist"))
        # Muse is old news: known, so never suggested, but not what you play now.
        self.assertEqual(roles, {"Bad Bunny": "seed", "SFDK": "seed", "Morad": "seed", "Muse": "known"})

    def test_v1_history(self):
        path = os.path.join(self.dir.name, "history.tsv")
        with open(path, "w", encoding="utf-8") as f:
            f.write("2026-07-13\tLEENALCHI - Here Comes That Crow\tcomodin\n")
        self.run_cli("importar", path)
        self.assertEqual(self.db.execute("SELECT role FROM artist WHERE key='leenalchi'").fetchone(), ("known",))


if __name__ == "__main__":
    unittest.main()
