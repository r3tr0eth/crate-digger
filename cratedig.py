#!/usr/bin/env python3
"""
crate-digger — music discovery that follows people, not crowds.

Streaming recommenders answer "what else do people who play X play?". For a
popular X that is just "other popular things" (Bad Bunny -> Dua Lipa). This
engine never uses that answer to find music. It uses it as a *veto list*.

    1. DIG    walk typed links made by humans, starting from what you listen to:
                 dj        a KEXP DJ played it within 3 tracks of your artist
                 sample    your artist sampled it, or shares a sample with it
                 producer  the same producer made it
                 bandcamp  Bandcamp Daily wrote about it
    2. VETO   drop what you know, and what the crowd around your artists plays.
    3. RANK   evidence x not-a-hit x unexplored territory x trust in the guide.
    4. LEARN  only "new AND liked" is a success. "I already knew it" is a miss.

There is no LLM: the explanation shown is the actual path that was walked, so
there is nothing to hallucinate. Standard library only.

    python3 cratedig.py semillas "Bad Bunny" "Kase.O"   # what you listen to
    python3 cratedig.py importar my_spotify_data.zip    # or your real history
    python3 cratedig.py                                 # today's track
    python3 cratedig.py voto flipa                      # flipa|bien|no|conocida
    python3 cratedig.py stats                           # is it actually working?
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import html
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

KEXP = "https://api.kexp.org/v2/"
MB = "https://musicbrainz.org/ws/2/"
LABS = "https://labs.api.listenbrainz.org/"
BANDCAMP_FEED = "https://daily.bandcamp.com/feed"
SIMILAR_ALGORITHM = (
    "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
)

HOUR, DAY = 3600, 86400
FOREVER = 3650 * DAY

SEEDS_PER_RUN = 4          # artists we start digging from each time
SHOWS_PER_SEED = 12        # KEXP shows opened per seed (all cached afterwards)
MB_SECONDS = 25            # MusicBrainz allows 1 req/s: dig a bit deeper each day
DJ_WEIGHT = {1: 0.34, 2: 0.22, 3: 0.14}   # by distance in the set
SAMPLE_WEIGHT = 0.50
SHARED_SAMPLE_WEIGHT = 0.35
PRODUCER_WEIGHT = 0.60     # divided by log2 of how many artists they work with
BANDCAMP_WEIGHT = 0.15
BANDCAMP_CITES_YOU = 0.35  # the article also mentions an artist of yours

VERDICTS = {"flipa": 1.0, "bien": 0.5, "no": 0.0, "conocida": 0.0}


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

def norm(name: str) -> str:
    """Comparison key: no accents, case or punctuation ('ROSALÍA' == 'rosalia')."""
    decomposed = unicodedata.normalize("NFKD", name or "").casefold()
    return "".join(c for c in decomposed if c.isalnum())


_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+", re.I)
_JOIN = re.compile(r"\s*(?:,|&|\+|/)\s*|\s+(?:x|y|e|con|and)\s+", re.I)


def credit_keys(credit: str) -> set[str]:
    """Every artist a credit may refer to. The whole string counts as well, so
    'Natos y Waor' still matches itself although 'y' is a separator."""
    keys = {norm(credit)}
    for part in _FEAT.split(credit or ""):
        keys.add(norm(part))
        keys.update(norm(p) for p in _JOIN.split(part))
    keys.discard("")
    return keys


# --------------------------------------------------------------------------
# Network: cached, polite, and able to live without any single source
# --------------------------------------------------------------------------

class SourceDown(Exception):
    pass


def http(url: str, body=None, timeout: float = 15) -> str:
    contact = os.environ.get("CRATEDIG_CONTACT")  # MusicBrainz appreciates one
    headers = {
        "User-Agent": "music-discovery-cli/2.0" + (f" ( {contact} )" if contact else ""),
        "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


class Net:
    """HTTP with an on-disk cache. A stale copy beats a dead server."""

    def __init__(self, db: sqlite3.Connection, fetch=http, sleep=time.sleep):
        self.db, self.fetch, self.sleep = db, fetch, sleep
        self.failed: dict[str, list[str]] = {}  # host -> what went wrong in this run
        self.mb_deadline = math.inf
        self._last_mb = 0.0

    @staticmethod
    def _key(url, body):
        return url if body is None else url + "#" + json.dumps(body, sort_keys=True)

    def cached(self, url, ttl, body=None):
        row = self.db.execute(
            "SELECT ts, body FROM http WHERE key=?", (self._key(url, body),)).fetchone()
        return row[1] if row and time.time() - row[0] < ttl else None

    def _download(self, url, body):
        """Runs in worker threads: must not touch the database."""
        error = None
        # MetaBrainz servers fail often and briefly; insisting does work.
        flaky = url.startswith((MB, LABS))
        for attempt in range(6 if flaky else 3):
            if url.startswith(MB) and time.time() > self.mb_deadline:
                return SourceDown(error or "sin tiempo hoy, sigue mañana")
            if attempt:
                self.sleep(min(3.0, 1.5 * attempt))
            try:
                return self.fetch(url, body, 8 if flaky else 15)
            except urllib.error.HTTPError as e:
                error = f"HTTP {e.code}"
                if e.code < 500 and e.code != 429:
                    break
            except (urllib.error.URLError, OSError) as e:
                error = str(getattr(e, "reason", e))[:80]
        return SourceDown(error)

    def many(self, urls, ttl, workers=4) -> dict[str, str]:
        """Fetch several GET urls; the ones that fail are simply missing."""
        out = {u: self.cached(u, ttl) for u in urls}
        todo = [u for u, v in out.items() if v is None]
        todo = [u for u in todo if not self.gave_up(self._host(u))]
        with ThreadPoolExecutor(workers) as pool:
            for url, res in zip(todo, pool.map(lambda u: self._download(u, None), todo)):
                out[url] = self._store(url, None, res)
        return {u: v for u, v in out.items() if v is not None}

    def get(self, url, ttl, body=None) -> str:
        hit = self.cached(url, ttl, body)
        if hit is not None:
            return hit
        host = self._host(url)
        if self.gave_up(host):
            return self._stale_or_fail(url, body, self.failed[host][-1])
        if host == "musicbrainz.org":
            self.sleep(max(0.0, self._last_mb + 1.1 - time.time()))
        res = self._download(url, body)
        if host == "musicbrainz.org":
            self._last_mb = time.time()
        text = self._store(url, body, res)
        return self._stale_or_fail(url, body, res) if text is None else text

    def gave_up(self, host) -> bool:
        return len(self.failed.get(host, ())) >= 2

    def _stale_or_fail(self, url, body, reason) -> str:
        old = self.cached(url, FOREVER, body)
        if old is None:
            raise SourceDown(str(reason))
        return old

    def _store(self, url, body, res):
        if isinstance(res, SourceDown):
            if not str(res).startswith("HTTP 4"):               # a 404 is no outage
                self.failed.setdefault(self._host(url), []).append(str(res))
            return self.cached(url, FOREVER, body)
        self.db.execute("REPLACE INTO http VALUES (?,?,?)",
                        (self._key(url, body), time.time(), res))
        self.db.commit()
        return res

    @staticmethod
    def _host(url):
        return urllib.parse.urlsplit(url).hostname or ""


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS http (key TEXT PRIMARY KEY, ts REAL, body TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- role: 'seed' you listen to it | 'liked' found here and loved | 'known' do not suggest
CREATE TABLE IF NOT EXISTS artist (
    key TEXT PRIMARY KEY, name TEXT, mbid TEXT, plays INTEGER DEFAULT 1, role TEXT);
CREATE TABLE IF NOT EXISTS pick (
    id INTEGER PRIMARY KEY, day TEXT, artist TEXT, title TEXT, route TEXT, guide TEXT,
    seed TEXT, zone TEXT, country TEXT, decade INTEGER, text TEXT, verdict TEXT);
"""


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def add_artist(db, name, role, plays=1, mbid=None) -> None:
    """Being a seed outranks being merely known."""
    db.execute(
        "INSERT INTO artist VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
        "plays = MAX(plays, excluded.plays), mbid = COALESCE(mbid, excluded.mbid), "
        "role = CASE WHEN excluded.role = 'known' THEN role ELSE excluded.role END",
        (norm(name), name.strip(), mbid, plays, role))


# --------------------------------------------------------------------------
# 1. DIG
# --------------------------------------------------------------------------

@dataclass
class Lead:
    """One human-made link between something you like and something else."""
    artist: str
    title: str
    route: str
    guide: str              # who to trust or distrust: a DJ, a producer, a column
    seed: str
    why: str
    weight: float
    source: str             # one night, one article or one producer is ONE proof
    mbids: tuple = ()
    recording: str | None = None
    year: int | None = None
    note: str = ""
    url: str = ""


@dataclass
class Candidate:
    leads: list = field(default_factory=list)
    country: str | None = None
    fame: float | None = None
    closeness: float | None = None      # share of their circle that is also yours
    factors: dict = field(default_factory=dict)
    score: float = 0.0

    @property
    def best(self) -> Lead:
        return max(self.leads, key=lambda l: l.weight)

    @property
    def zone(self) -> str:
        if self.closeness is None:
            return "sin datos"
        return "cerca" if self.closeness >= 0.15 else "medio" if self.closeness >= 0.03 else "lejos"

    @property
    def evidence(self) -> float:
        """Noisy-or: independent links add up, and no single one is certain."""
        miss = 1.0
        for lead in self.leads:
            miss *= 1 - lead.weight
        return 1 - miss


def _year(text) -> int | None:
    if text == "1950-01-01":        # KEXP's way of saying "unknown" (7% of plays)
        return None
    m = re.match(r"(\d{4})", text or "")
    return int(m[1]) if m else None


def kexp_plays_url(name: str) -> str:
    return KEXP + "plays/?" + urllib.parse.urlencode({"limit": 60, "artist": name})


def tracks(raw: str) -> list[dict]:
    return [p for p in json.loads(raw)["results"]
            if p.get("play_type") == "trackplay" and p.get("artist") and p.get("song")]


def dig_dj(net: Net, seed: str, rng: random.Random) -> list[Lead]:
    key = norm(seed)
    try:
        plays = tracks(net.get(kexp_plays_url(seed), 3 * DAY))
    except SourceDown:
        return []
    # KEXP matches substrings, so make sure that it really is this artist.
    # Skip shows that may still be on air: they would be cached half-finished.
    limit = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)
    shows = sorted({p["show"] for p in plays if key in credit_keys(p["artist"])
                    and dt.datetime.fromisoformat(p["airdate"]) < limit})
    shows = rng.sample(shows, min(SHOWS_PER_SEED, len(shows)))
    set_url = {s: f"{KEXP}plays/?show_ids={s}&limit=200" for s in shows}
    info_url = {s: f"{KEXP}shows/{s}/" for s in shows}
    got = net.many([*set_url.values(), *info_url.values()], FOREVER)

    leads = []
    for show in shows:
        if set_url[show] not in got:
            continue
        played = tracks(got[set_url[show]])[::-1]           # oldest first
        info = json.loads(got.get(info_url[show], "{}"))
        program = info.get("program_name") or "KEXP"
        dj = ", ".join(info.get("host_names") or [])
        # A nameless guest is nobody to learn from: trust the programme instead.
        named = dj and "guest" not in dj.lower()
        guide = f"dj:{dj if named else program}"
        dj = dj if named else "Un DJ invitado"
        mine = [i for i, p in enumerate(played) if key in credit_keys(p["artist"])]
        for i in mine:
            for j in range(max(0, i - 3), min(len(played), i + 4)):
                p, gap = played[j], abs(i - j)
                if j in mine:
                    continue
                where = "justo " if gap == 1 else f"{gap} temas "
                where += "después de" if j > i else "antes de"
                leads.append(Lead(
                    p["artist"].strip(), p["song"].strip(), "dj", guide, seed,
                    f"{dj} la pinchó en «{program}» de KEXP ({p['airdate'][:10]}), "
                    f"{where} «{played[i]['song'].strip()}» de {played[i]['artist'].strip()}.",
                    DJ_WEIGHT[gap], f"show:{show}",
                    tuple(p.get("artist_ids") or ()), p.get("recording_id"),
                    _year(p.get("release_date")), (p.get("comment") or "").strip()))
    return leads


def credit(recording: dict) -> str:
    return "".join(c.get("name", "") + c.get("joinphrase", "")
                   for c in recording.get("artist-credit") or [])


def mb(net: Net, path: str):
    return json.loads(net.get(MB + path + "&fmt=json", 90 * DAY))


def dig_credits(net: Net, seed: str, mbid: str | None, deadline: float) -> list[Lead]:
    """Liner notes: samples and producers. Cached, so the graph grows daily."""
    leads: list[Lead] = []

    def lead(rec, route, guide, why, weight, source):
        who = credit(rec)
        if who:
            leads.append(Lead(
                who, rec["title"], route, guide, seed, why, weight, source,
                tuple(c["artist"]["id"] for c in rec["artist-credit"] if c.get("artist")),
                rec.get("id"), _year(rec.get("first-release-date"))))

    def page(offset):
        return (f"recording?artist={mbid}&inc=artist-credits+recording-rels+artist-rels"
                f"&limit=100&offset={offset}")

    if not mbid:
        return leads
    try:
        first = mb(net, page(0))
        songs, fresh = list(first["recordings"]), 0
        for offset in range(100, first.get("recording-count", 0), 100):
            is_cached = net.cached(MB + page(offset) + "&fmt=json", 90 * DAY) is not None
            if not is_cached and (fresh or time.time() > deadline):
                continue
            fresh += not is_cached
            songs += mb(net, page(offset))["recordings"]

        producers, sources = collections.OrderedDict(), collections.OrderedDict()
        for song in songs:
            for rel in song.get("relations", []):
                other = rel.get("recording")
                if rel["type"] == "samples material" and other:
                    if rel["direction"] == "forward":
                        sources[other["id"]] = (other, song["title"])
                        lead(other, "sample", "sample", f"{seed} la sampleó en «{song['title']}».",
                             SAMPLE_WEIGHT, other["id"])
                    else:
                        lead(other, "sample", "sample", f"Samplea «{song['title']}» de {seed}.",
                             SAMPLE_WEIGHT, other["id"])
                elif rel["type"] == "producer" and rel.get("artist", {}).get("id") not in (None, mbid):
                    producers.setdefault(rel["artist"]["id"], (rel["artist"]["name"], song["title"]))

        for rid, (source, mine) in sources.items():
            if time.time() > deadline:
                break
            for rel in mb(net, f"recording/{rid}?inc=recording-rels+artist-credits").get("relations", []):
                if rel["type"] == "samples material" and rel["direction"] == "backward":
                    lead(rel["recording"], "sample", "sample",
                         f"Usa el mismo sample que «{mine}» de {seed}: «{source['title']}» "
                         f"de {credit(source)}.", SHARED_SAMPLE_WEIGHT, rid)

        for pid, (name, mine) in producers.items():
            if time.time() > deadline:
                break
            works = [r["recording"] for r in
                     mb(net, f"artist/{pid}?inc=recording-rels+artist-credits").get("relations", [])
                     if r["type"] == "producer" and r.get("recording")]
            # Someone who produces for everybody says little about you.
            spread = math.log2(2 + len({norm(credit(w)) for w in works}))
            for work in works:
                lead(work, "producer", f"producer:{name}",
                     f"La produce {name}, que también produjo «{mine}» de {seed}.",
                     PRODUCER_WEIGHT / spread, f"producer:{pid}")
    except SourceDown:
        pass            # keep whatever was found before the source went away
    return leads


def parse_article(page: str) -> list[dict]:
    """Bandcamp Daily embeds a JSON description of every record it features."""
    out = []
    for blob in re.findall(r'data-player-infos="([^"]*)"', page):
        try:
            out += [p for p in json.loads(html.unescape(blob)) if p.get("tracklist")]
        except (ValueError, TypeError, AttributeError):
            continue
    return out


def dig_bandcamp(net: Net, mine: list[str], rng: random.Random, articles=4) -> list[Lead]:
    try:
        feed = ET.fromstring(net.get(BANDCAMP_FEED, 12 * HOUR).encode())
    except (SourceDown, ET.ParseError):
        return []
    items = [{t: (i.findtext(t) or "").strip() for t in ("title", "link", "category")}
             for i in feed.iter("item")]
    items = [i for i in items if i["link"].startswith("https://daily.bandcamp.com/")]
    chosen = rng.sample(items, min(articles, len(items)))
    pages = net.many([i["link"] for i in chosen], FOREVER)
    leads = []
    for item in chosen:
        page = pages.get(item["link"])
        if not page:
            continue
        text = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style).*?</\1>", " ", page)))
        cited = next((a for a in mine if len(a) > 3 and
                      re.search(rf"(?<!\w){re.escape(a)}(?!\w)", text)), None)
        for player in parse_article(page):
            track = next((t for t in player["tracklist"] if t.get("track_number") ==
                          player.get("featured_track_number")), player["tracklist"][0])
            artist = track.get("artist") or player.get("band_name")
            if not artist or not track.get("track_title"):
                continue
            why = f"Reseñada en Bandcamp Daily: «{item['title']}»."
            if cited:
                why = f"Reseñada en Bandcamp Daily, en un artículo que también cita a {cited}: «{item['title']}»."
            leads.append(Lead(
                artist, track["track_title"], "bandcamp", f"bandcamp:{item['category'] or 'Daily'}",
                cited or "", why, BANDCAMP_CITES_YOU if cited else BANDCAMP_WEIGHT, item["link"],
                url=player.get("tralbum_url") or item["link"]))
    return leads


# --------------------------------------------------------------------------
# 2. VETO
# --------------------------------------------------------------------------

def resolve_mbids(db, net: Net) -> None:
    """Find seeds' MusicBrainz ids. KEXP tags its plays, which saves a search."""
    rows = db.execute("SELECT key, name FROM artist WHERE role != 'known' AND mbid IS NULL").fetchall()
    got = net.many([kexp_plays_url(name) for _, name in rows], 3 * DAY)
    for key, name in rows:
        ids = collections.Counter(
            p["artist_ids"][0] for p in tracks(got.get(kexp_plays_url(name), '{"results":[]}'))
            if norm(p["artist"]) == key and len(p.get("artist_ids") or []) == 1)
        mbid = ids.most_common(1)[0][0] if ids else None
        if not mbid:
            try:
                query = urllib.parse.quote(f'artist:"{name}"')
                found = mb(net, f"artist?query={query}&limit=5").get("artists", [])
                mbid = next((a["id"] for a in found if norm(a["name"]) == key), None)
            except SourceDown:
                continue
        db.execute("UPDATE artist SET mbid=? WHERE key=?", (mbid, key))
    db.commit()


def similar_url(mbid: str) -> str:
    return f"{LABS}similar-artists/json?artist_mbids={mbid}&algorithm={SIMILAR_ALGORITHM}"


def crowd(db, net: Net) -> dict[str, set[str]]:
    """What people who play each of your artists also play: the stuff you will
    bump into anyway. Only for artists you came with. Around the ones discovered
    here, 'what everybody plays' is still news to you.
    One request per artist, so that each list survives on its own in the cache."""
    ids = dict(db.execute("SELECT mbid, name FROM artist WHERE role='seed' AND mbid IS NOT NULL"))
    got = net.many([similar_url(m) for m in ids], 30 * DAY)
    out = {}
    for mbid, name in ids.items():
        try:
            rows = json.loads(got[similar_url(mbid)])
            out[name] = {r["artist_mbid"] for r in rows} | {norm(r["name"]) for r in rows} - {""}
        except (KeyError, ValueError, TypeError):
            continue
    return out


def merge(leads: list[Lead], banned: set[str]) -> dict[str, Candidate]:
    cands: dict[str, Candidate] = {}
    for lead in leads:
        keys = credit_keys(lead.artist)
        if not keys or (keys | set(lead.mbids)) & banned or "variousartists" in keys:
            continue
        cand = cands.setdefault(norm(lead.artist), Candidate())
        same = next((l for l in cand.leads if l.source == lead.source), None)
        if same is None:
            cand.leads.append(lead)
        elif lead.weight > same.weight:
            cand.leads[cand.leads.index(same)] = lead
    return cands


# --------------------------------------------------------------------------
# 3. RANK
# --------------------------------------------------------------------------

def enrich(net: Net, cands: list[Candidate], circle: set[str]) -> None:
    """Fame, country and distance, one batch request each. All of them optional:
    what we cannot find out stays None and does not count against anybody."""
    by_rec = {c.best.recording: c for c in cands if c.best.recording}
    by_artist = collections.defaultdict(list)
    for c in cands:
        if c.best.mbids:
            by_artist[c.best.mbids[0]].append(c)

    def ask(dataset, body):
        try:
            rows = json.loads(net.get(LABS + dataset + "/json", 30 * DAY, body)) if body else []
            return [r for r in rows if isinstance(r, dict)]
        except (SourceDown, ValueError, TypeError):
            return []

    for row in ask("bulk-tag-lookup", [{"recording_mbid": r} for r in sorted(by_rec)]):
        # `percent` is the popularity rank inside a tag: ~0 is a hit
        # ("De música ligera" is 0.003). 1.0 just means "no data".
        c, p = by_rec.get(row.get("recording_mbid")), row.get("percent")
        if c and p is not None and p < 1:
            c.fame = min(p, c.fame if c.fame is not None else 1)
    for row in ask("artist-country-code-from-artist-mbid", [{"artist_mbid": a} for a in sorted(by_artist)]):
        for c in by_artist.get(row.get("artist_mbid"), []):
            c.country = row.get("country_code")
    # Co-listening is a poor source of music but a decent ruler.
    around = collections.defaultdict(set)
    if by_artist:
        for row in ask("similar-artists", [{"artist_mbids": sorted(by_artist), "algorithm": SIMILAR_ALGORITHM}]):
            around[row.get("reference_mbid")].add(row.get("artist_mbid"))
    for mbid, theirs in around.items():
        if len(theirs) >= 10:                       # fewer is an anecdote
            for c in by_artist.get(mbid, []):
                c.closeness = len(theirs & circle) / len(theirs)


class Trust:
    """What your votes say about guides (who sent it) and zones (how far it was).

    Thompson sampling: draw from what we believe rather than using the average,
    so barely known options still get their chance. A guide borrows its route's
    record, so one bad pick does not bury a DJ and one good one does not crown them."""

    def __init__(self, db, rng: random.Random | None):
        self.rng, self.drawn = rng, {}              # rng=None -> plain averages
        self.votes = collections.defaultdict(list)
        for route, guide, zone, verdict in db.execute(
                "SELECT route, guide, zone, verdict FROM pick WHERE verdict IS NOT NULL"):
            for arm in (("route", route), ("guide", guide), ("zone", zone)):
                self.votes[arm].append(VERDICTS[verdict])

    def _draw(self, arm, prior):
        if arm not in self.drawn:
            v = self.votes[arm]
            a, b = 4 * prior + sum(v), 4 * (1 - prior) + len(v) - sum(v)
            self.drawn[arm] = self.rng.betavariate(a, b) if self.rng else a / (a + b)
        return self.drawn[arm]

    def guide(self, route, guide) -> float:
        v = self.votes[("route", route)]
        return self._draw(("guide", guide), (2 + sum(v)) / (4 + len(v)))

    def zone(self, zone) -> float:
        return self._draw(("zone", zone), 0.5)


def rank(db, net: Net, cands: dict[str, Candidate], circle: set[str], rng) -> list[Candidate]:
    trust = Trust(db, rng)
    recent = db.execute(
        "SELECT route, seed, country, decade FROM pick ORDER BY id DESC LIMIT 10").fetchall()
    seen = [collections.Counter(v for v in col if v) for col in zip(*recent)] or [collections.Counter()] * 4

    def evaluate(c: Candidate):
        b = c.best
        c.factors = {
            "evidencia": c.evidence,
            "no es un hit": 1.0 if c.fame is None else max(0.05, min(1.0, c.fame / 0.10)),
            "territorio": (0.75 ** seen[0][b.route] * 0.75 ** seen[1][b.seed]
                           * 0.60 ** seen[2][c.country]
                           * 0.85 ** seen[3][b.year // 10 * 10 if b.year else None]),
            "distancia": trust.zone(c.zone),
            "guía": trust.guide(b.route, b.guide),
        }
        c.score = math.prod(c.factors.values())

    pool = list(cands.values())
    rng.shuffle(pool)                       # ties are common: do not favour one source
    for c in pool:
        evaluate(c)
    pool.sort(key=lambda c: -c.score)
    top = pool[:40]
    enrich(net, top, circle)
    for c in top:
        evaluate(c)
    return sorted(top, key=lambda c: -c.score)


def dig(db, net: Net, rng: random.Random) -> list[Candidate]:
    seeds = db.execute(
        "SELECT name, mbid, plays, role FROM artist WHERE role IN ('seed','liked')").fetchall()
    if not seeds:
        sys.exit('No sé qué escuchas todavía. Empieza por:\n'
                 '  python3 cratedig.py semillas "Bad Bunny" "Kase.O" ...\n'
                 'o importa tu historial de Spotify:\n'
                 '  python3 cratedig.py importar my_spotify_data.zip')
    net.mb_deadline = time.time() + MB_SECONDS / 2
    resolve_mbids(db, net)
    mbids = dict(db.execute("SELECT name, mbid FROM artist"))
    obvious = crowd(db, net)
    blind = [name for name, _, _, role in seeds if role == "seed" and name not in obvious]
    # Weighted draw without replacement. Artists found here count triple: that
    # is how the walk drifts away from home instead of circling around it.
    # Those whose crowd we cannot see go last: we could not tell what is obvious.
    order = sorted(seeds, key=lambda s: (s[0] in blind, -rng.random() ** (
        1 / ((3 if s[3] == "liked" else 1) * math.sqrt(max(1, s[2]))))))
    today = [s[0] for s in order[:SEEDS_PER_RUN]]

    leads = dig_bandcamp(net, [s[0] for s in seeds], rng)
    for seed in today:
        leads += dig_dj(net, seed, rng)
    net.mb_deadline = time.time() + MB_SECONDS
    for seed in today:
        leads += dig_credits(net, seed, mbids.get(seed), net.mb_deadline)

    known = {r[0] for r in db.execute("SELECT key FROM artist")}
    known |= {r[0] for r in db.execute("SELECT mbid FROM artist WHERE mbid IS NOT NULL")}
    known |= {norm(r[0]) for r in db.execute("SELECT artist FROM pick")}
    if blind:
        print(f"aviso: no sé qué es lo obvio alrededor de {', '.join(blind)} "
              "(sin datos en ListenBrainz ahora mismo); puede colarse algo conocido.", file=sys.stderr)
    for host, reasons in net.failed.items():
        print(f"aviso: {host} no responde bien ({reasons[-1]}); sigo con lo demás.", file=sys.stderr)
    circle = set().union(*obvious.values())
    return rank(db, net, merge(leads, known | circle), circle, rng)


# --------------------------------------------------------------------------
# Output and commands
# --------------------------------------------------------------------------

def describe(c: Candidate) -> str:
    b = c.best
    q = urllib.parse.quote_plus(f"{b.artist} {b.title}")
    extra = [l for l in sorted(c.leads, key=lambda l: -l.weight) if l is not b]
    lines = [f"\U0001F3B5 {b.artist} — {b.title}"]
    far = {"cerca": "cerca de lo tuyo", "medio": "a medio camino", "lejos": "lejos de lo tuyo"}
    facts = [x for x in (c.country, f"edición de {b.year}" if b.year else "", far.get(c.zone)) if x]
    if facts:
        lines.append(" · ".join(facts))
    lines += ["", b.why]
    if extra:
        lines.append(f"Y además: {extra[0].why}")
    if b.note:
        note = " ".join(b.note.split())
        lines.append(f"Nota del DJ: {note if len(note) <= 240 else note[:239] + '…'}")
    lines += ["", f"\U0001F3AC https://www.youtube.com/results?search_query={q}",
              f"\U0001F4BF {b.url or 'https://bandcamp.com/search?q=' + q}"]
    return "\n".join(lines)


def telegram(method: str, payload: dict) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    return json.loads(http(f"https://api.telegram.org/bot{token}/{method}", payload, 30))


def pull_votes(db) -> int:
    """Collect button presses. This consumes the bot's pending updates, so the
    bot must not be shared with another program that also reads them."""
    row = db.execute("SELECT value FROM meta WHERE key='tg_offset'").fetchone()
    done = 0
    for up in telegram("getUpdates", {"offset": int(row[0]) if row else 0,
                                      "allowed_updates": ["callback_query"]}).get("result", []):
        db.execute("REPLACE INTO meta VALUES ('tg_offset', ?)", (str(up["update_id"] + 1),))
        press = up.get("callback_query") or {}
        chat = str(press.get("message", {}).get("chat", {}).get("id"))
        m = re.fullmatch(r"v:(\d+):(\w+)", press.get("data") or "")
        if m and m[2] in VERDICTS and chat == os.environ["TELEGRAM_CHAT_ID"]:
            done += vote(db, m[2], int(m[1])) is not None
            try:
                telegram("answerCallbackQuery", {"callback_query_id": press["id"], "text": "Apuntado"})
            except OSError:
                pass        # only cosmetic, and it expires after a while
    db.commit()
    return done


def vote(db, verdict: str, pick_id: int | None = None):
    row = db.execute(
        "SELECT id, artist, title FROM pick WHERE id=?" if pick_id else
        "SELECT id, artist, title FROM pick WHERE ? IS NULL ORDER BY id DESC LIMIT 1",
        (pick_id,)).fetchone()
    if not row:
        return None
    db.execute("UPDATE pick SET verdict=? WHERE id=?", (verdict, row[0]))
    # Changing your mind must also undo the seed that the first vote created.
    db.execute("DELETE FROM artist WHERE key=? AND role='liked'", (norm(row[1]),))
    if verdict == "flipa":
        add_artist(db, row[1], "liked")
    elif verdict == "conocida":
        add_artist(db, row[1], "known")
    db.commit()
    return row


def cmd_today(db, args, net=None) -> None:
    need = [v for v in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(v)]
    if args.telegram and need:
        sys.exit(f"Para --telegram define {' y '.join(need)}.")
    if args.telegram and args.votos:
        pull_votes(db)
    day = dt.date.today().isoformat()
    today = db.execute("SELECT id, text FROM pick WHERE day=? ORDER BY id", (day,)).fetchall()
    # Asking twice gives the same song, so a failed delivery can just be retried.
    if today and not args.otra and not args.detalle:
        pick_id, text = today[-1]
    else:
        rng = random.Random(f"{day}/{len(today)}")
        ranked = dig(db, net or Net(db), rng)
        if not ranked:
            sys.exit("Hoy no he encontrado nada que merezca la pena. Añade más semillas "
                     "o prueba más tarde si alguna fuente está caída.")
        if args.detalle:
            for c in ranked[:15]:
                f = "  ".join(f"{k} {v:.2f}" for k, v in c.factors.items())
                print(f"{c.score:.3f}  {c.best.artist} — {c.best.title}\n       {f}\n       {c.best.why}")
            return
        c = ranked[0]
        b, text = c.best, describe(c)
        pick_id = db.execute(
            "INSERT INTO pick (day,artist,title,route,guide,seed,zone,country,decade,text) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (day, b.artist, b.title, b.route, b.guide, b.seed, c.zone, c.country,
             b.year // 10 * 10 if b.year else None, text)).lastrowid
        db.commit()
    print(text)
    if args.telegram:
        message = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text}
        if args.votos:
            faces = {"flipa": "\U0001F525 Flipa", "bien": "\U0001F44D Bien",
                     "no": "\U0001F44E No", "conocida": "\U0001F971 La conocía"}
            message["reply_markup"] = {"inline_keyboard": [
                [{"text": t, "callback_data": f"v:{pick_id}:{v}"} for v, t in faces.items()]]}
        try:
            telegram("sendMessage", message)
        except OSError as e:
            sys.exit(f"Telegram ha fallado ({getattr(e, 'reason', e)}). Vuelve a lanzarlo: saldrá la misma canción.")
    else:
        print("\nVota: python3 cratedig.py voto flipa | bien | no | conocida")


def cmd_seeds(db, args) -> None:
    for name in args.artistas:
        if args.quitar:
            db.execute("DELETE FROM artist WHERE key=?", (norm(name),))
        elif norm(name):
            add_artist(db, name, "seed")
    db.commit()
    rows = db.execute("SELECT name, role FROM artist WHERE role != 'known' ORDER BY role DESC, plays DESC, name")
    for name, role in rows:
        print(f"{'escuchas' if role == 'seed' else 'descubierto'}\t{name}")


def cmd_vote(db, args) -> None:
    row = vote(db, args.veredicto, args.id)
    print(f"Apuntado: {row[1]} — {row[2]}: {args.veredicto}" if row else "No hay ninguna canción que votar.")


def spotify_rows(path: str):
    """(artist, ms, ISO time) from Spotify's export, extended or basic, zip or folder."""
    def is_history(name):
        base = os.path.basename(name).lower()
        return base.endswith(".json") and "streaming" in base and "history" in base and "video" not in base
    if os.path.isdir(path):
        names = [os.path.join(d, f) for d, _, fs in os.walk(path) for f in fs if is_history(f)]
        files = (open(n, "rb").read() for n in names)
    elif zipfile.is_zipfile(path):
        z = zipfile.ZipFile(path)
        files = (z.read(n) for n in z.namelist() if is_history(n))
    else:
        files = iter([open(path, "rb").read()])
    for blob in files:
        for r in json.loads(blob):
            artist = r.get("master_metadata_album_artist_name") or r.get("artistName")
            if artist:
                yield artist, r.get("ms_played", r.get("msPlayed", 0)), r.get("ts") or r.get("endTime") or ""


def cmd_import(db, args) -> None:
    if args.ruta.endswith(".tsv"):                      # history from crate-digger v1
        with open(args.ruta, encoding="utf-8") as f:
            old = [ln.split("\t")[1].split(" - ")[0] for ln in f if "\t" in ln]
        for name in old:
            add_artist(db, name, "known")
        db.commit()
        print(f"{len(set(map(norm, old)))} artistas ya recomendados no volverán a salir.")
        return
    total, recent, names = collections.Counter(), collections.Counter(), {}
    rows = [(a, t) for a, ms, t in spotify_rows(args.ruta) if ms >= 30000]
    if not rows:
        sys.exit("Ahí no hay historial de Spotify (busco Streaming_History_Audio_*.json).")
    last = max(t for _, t in rows)[:10]
    since = (dt.date.fromisoformat(last) - dt.timedelta(days=365)).isoformat()
    for artist, t in rows:
        names[norm(artist)] = artist
        total[norm(artist)] += 1
        recent[norm(artist)] += t[:10] >= since
    for key, n in total.items():
        if n >= 3 and key:                              # once or twice is not knowing
            add_artist(db, names[key], "known", n)
    seeds = [k for k, n in recent.most_common(args.semillas) if n >= 3 and k]
    for key in seeds:
        add_artist(db, names[key], "seed", recent[key])
    db.commit()
    print(f"{len(rows)} escuchas. {sum(n >= 3 for n in total.values())} artistas que ya conoces, vetados.\n"
          f"Semillas (lo que más has oído en el último año): {', '.join(names[k] for k in seeds)}")


def cmd_stats(db, args) -> None:
    rows = db.execute("SELECT route, guide, zone, verdict FROM pick").fetchall()
    judged = [r for r in rows if r[3]]
    print(f"{len(rows)} canciones, {len(judged)} votadas.")
    if not judged:
        return
    good = sum(r[3] in ("flipa", "bien") for r in judged)
    old = sum(r[3] == "conocida" for r in judged)
    print(f"Nuevas y te gustaron: {good} ({good / len(judged):.0%}). "
          f"Ya las conocías: {old} ({old / len(judged):.0%}).")
    if len(judged) < 20:
        print("Con menos de 20 votos, estos porcentajes todavía son ruido.")
    trust = Trust(db, None)
    guides = collections.Counter((r[0], r[1]) for r in judged)
    zones = collections.Counter(r[2] for r in judged)
    print("\nEn quién confía ahora:")
    for key, n in sorted(guides.items(), key=lambda kv: -trust.guide(*kv[0])):
        print(f"  {trust.guide(*key):.2f}  {key[1]}  ({n})")
    print("\nA qué distancia acierta más:")
    for zone, n in sorted(zones.items(), key=lambda kv: -trust.zone(kv[0])):
        print(f"  {trust.zone(zone):.2f}  {zone}  ({n})")


def main(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description="Descubre música siguiendo a personas, no a la masa.")
    ap.add_argument("--db", default=os.environ.get("CRATEDIG_DB", "cratedig.db"), help="Fichero de memoria.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("hoy", help="La canción de hoy (por defecto).")
    p.add_argument("--otra", action="store_true", help="Descarta la de hoy y busca otra.")
    p.add_argument("--detalle", action="store_true", help="Enseña el ranking y sus factores, sin elegir.")
    p.add_argument("--telegram", action="store_true", help="Entrégala también por Telegram.")
    p.add_argument("--votos", action="store_true", help="Con --telegram: botones de voto (bot dedicado).")
    p.set_defaults(run=cmd_today)
    p = sub.add_parser("semillas", help="Ver, añadir o quitar artistas que escuchas.")
    p.add_argument("artistas", nargs="*")
    p.add_argument("--quitar", action="store_true")
    p.set_defaults(run=cmd_seeds)
    p = sub.add_parser("voto", help="Di qué te ha parecido.")
    p.add_argument("veredicto", choices=list(VERDICTS))
    p.add_argument("id", nargs="?", type=int)
    p.set_defaults(run=cmd_vote)
    p = sub.add_parser("importar", help="Historial de Spotify (zip o carpeta) o history.tsv.")
    p.add_argument("ruta")
    p.add_argument("--semillas", type=int, default=25)
    p.set_defaults(run=cmd_import)
    p = sub.add_parser("stats", help="¿Está acertando?")
    p.set_defaults(run=cmd_stats)

    head = argv[2:] if argv[:1] == ["--db"] else argv
    if (not head or head[0].startswith("--")) and not {"-h", "--help"} & set(head):
        argv[len(argv) - len(head):] = ["hoy", *head]
    args = ap.parse_args(argv)
    args.run(open_db(args.db), args)


if __name__ == "__main__":
    main()
