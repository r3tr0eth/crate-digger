# crate-digger 🎧

**Music discovery that follows people, not crowds.**

Recommenders answer *"what else do people who play X play?"*. For a popular X,
the answer is just other popular things: play Bad Bunny, get Dua Lipa. That is
not discovery, you were going to hear her anyway.

`crate-digger` does what a record digger does: it reads the credits, listens to
what a good DJ plays next, and ignores what everybody already knows. One song a
day, with the real path that led to it:

```
🎵 Eddie Palmieri — Bajo con tumbao
US · edición de 1984 · lejos de lo tuyo

DJ Miss Ashley la pinchó en «Variety Mix» de KEXP (2026-02-08), justo después
de «Una velita» de Bad Bunny.
Y además: DJ Miss Ashley la pinchó en «Variety Mix» de KEXP (2025-09-14),
2 temas antes de «Mazas y catapultas» de Kase.O.
```

No LLM, no API keys, no accounts, no dependencies. Python 3.9+.

## Use

```bash
# 1. Tell it what you listen to...
python3 cratedig.py semillas "Bad Bunny" "Kase.O" "Mala Rodríguez"

# ...or, much better, import your real history (see below)
python3 cratedig.py importar my_spotify_data.zip

# 2. Today's song (asking again returns the same one; --otra gets another)
python3 cratedig.py

# 3. Vote. This is what makes it yours
python3 cratedig.py voto flipa      # or: bien | no | conocida

# See the ranking and every factor behind it
python3 cratedig.py hoy --detalle

# Is it actually working?
python3 cratedig.py stats
```

**Import your history if you can.** It is the difference between guessing what
you know and knowing it. Ask for *Extended streaming history* in your Spotify
privacy settings (it can take up to 30 days), then import the zip. Only artist
names and play counts are stored, on your machine. Everything you have played
three times or more is vetoed; what you played most in the last year becomes a
seed.

The first run takes about a minute. Everything is cached in `cratedig.db`, and
the credits graph gets a bit deeper every day.

## How it works

**1. Dig.** From four of your artists each day, follow links made by humans:

| Route | The link | Source |
|---|---|---|
| `dj` | A DJ played it within 3 tracks of your artist | KEXP playlists |
| `sample` | Your artist sampled it, or both sampled the same record | MusicBrainz |
| `producer` | The same producer made it (the more artists they work with, the less it counts) | MusicBrainz |
| `bandcamp` | Bandcamp Daily reviewed it; better if the article cites your artist | Bandcamp Daily |

**2. Veto.** Out goes everything you know, and everything the crowd around your
artists plays. This is the key idea: co-listening data (ListenBrainz) is used as
a **blacklist**, never as a source.

**3. Rank.** `evidence × not-a-hit × unexplored territory × distance × trust`

- *Evidence* combines independent links. One night with one DJ counts once.
- *Territory* sinks countries, decades, routes and seeds you got recently.
- *Distance* is how much their circle overlaps with yours. No sweet spot is
  hard-coded: your votes find it.
- *Trust* is per DJ, producer and column. It ends up finding *your* DJs.

**4. Learn.** Success means **new and liked**. "I already knew it" counts as a
failure, exactly like "no": that is what separates this from an engagement
metric. Trust is Thompson sampling, so it keeps giving chances to guides it
knows little about. An artist you love becomes a seed with triple weight, so the
search drifts away from where you started.

## Telegram

```bash
TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python3 cratedig.py hoy --telegram --votos
```

If delivery fails, run it again: you get the same song. `--votos` adds vote
buttons, collected on the next run. It reads the bot's pending updates, and
Telegram keeps those for 24 hours, so use a bot that nothing else reads, and run
it at least daily. Without `--votos` the bot is only used to send.

## Honest limits

- KEXP is a Seattle station. It covers Latin music and hip-hop well, and Spanish
  rock or street rap poorly. For those, credits do the work.
- MusicBrainz credits are written by volunteers: precise, but far from complete.
- A DJ playing two songs together does not mean you will like the second one.
  That is what votes are for, and it needs about 20 of them to say anything.
- MetaBrainz servers (MusicBrainz, ListenBrainz) fail often. The rest keeps
  working and it tells you what was missing. The similar-artists dataset is
  experimental and could disappear.

## Settings

| Variable | Meaning |
|---|---|
| `CRATEDIG_DB` | Path of the memory file (default `cratedig.db`), same as `--db` |
| `CRATEDIG_CONTACT` | Optional URL or email sent to the sources in the User-Agent. MusicBrainz asks for one |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | For `--telegram` |

Coming from v1? `python3 cratedig.py importar history.tsv` keeps its memory.

Tests: `python3 -m unittest discover -s tests`

## License

[MIT](LICENSE) — built by [@r3tr0eth](https://github.com/r3tr0eth).
