#!/usr/bin/env python3
"""
crate-digger — anti-echo-chamber music discovery, independent of any streaming
service's recommender.

The idea is not a trained model: it's a *rotating exploration axis* + editorial
sources + a memory of what you've already been shown. Each weekday pushes the
search in a deliberately different direction so it can never collapse into your
comfort zone (which is exactly what engagement-optimised recommenders do).

Works with any LLM through two backends (Anthropic and OpenAI-compatible, which
also covers DeepSeek, OpenRouter, Groq, Ollama...). Zero third-party deps: only
the Python standard library.

Usage:
    python3 cratedig.py                 # pick today's track, print it
    python3 cratedig.py --dry-run       # print the assembled prompt, no LLM call
    python3 cratedig.py --telegram      # also deliver to Telegram (env below)
    python3 cratedig.py --config my.toml

Config: environment variables or a TOML file (see config.example.toml).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.request
import urllib.error

# The 7 rotating axes — the heart of the anti-bias design. Index = weekday
# (Monday=0). Each day forces a different *direction* of exploration.
AXES = {
    0: "un artista poco conocido a un par de saltos del gusto base (adyacente pero no lo de siempre)",
    1: "un genero o etiqueta que probablemente no escuche (sal de sus generos habituales)",
    2: "otro pais o escena musical (rota el mundo: Asia, Brasil, Africa, paises nordicos, mundo arabe...)",
    3: "otra epoca o decada distinta a la que suele escuchar",
    4: "un lanzamiento independiente o reciente (sellos indie, Bandcamp, autoeditados)",
    5: "una joya de catalogo de un artista que ya le gusta (deep cut, no el single obvio)",
    6: "comodin: la eleccion de un curador humano de prestigio (KEXP, Bandcamp Daily, NPR Music, Gilles Peterson, La Blogotheque)",
}

DEFAULT_SOURCES = (
    "Bandcamp Daily, KEXP Song of the Day, NPR Music (New Music Friday / Tiny Desk), "
    "Gilles Peterson, La Blogotheque, Pitchfork, y datos abiertos (MusicBrainz, ListenBrainz)"
)

SYSTEM = (
    "Eres un cazatalentos musical que ayuda a descubrir musica FUERA de lo "
    "mainstream y del recomendador de las plataformas. No optimizas por "
    "popularidad ni por que siga escuchando: optimizas por descubrimiento real. "
    "Nunca inventes canciones, artistas ni enlaces: deben ser reales."
)


def load_config(path: str | None) -> dict:
    """Config from a TOML file (optional) overlaid by environment variables."""
    cfg: dict = {}
    if path and os.path.exists(path):
        try:
            import tomllib  # py3.11+
            with open(path, "rb") as f:
                cfg = tomllib.load(f)
        except ModuleNotFoundError:
            sys.exit("Config TOML necesita Python 3.11+ (o usa variables de entorno).")
    env = os.environ.get
    cfg.setdefault("provider", env("CRATEDIG_PROVIDER", "openai"))
    cfg.setdefault("model", env("CRATEDIG_MODEL", "gpt-4o-mini"))
    cfg.setdefault("base_url", env("CRATEDIG_BASE_URL", "https://api.openai.com/v1"))
    cfg.setdefault("api_key", env("CRATEDIG_API_KEY") or env("OPENAI_API_KEY") or env("ANTHROPIC_API_KEY", ""))
    cfg.setdefault("language", env("CRATEDIG_LANG", "es"))
    cfg.setdefault("taste", env("CRATEDIG_TASTE", "abierto a todo; sorprendeme"))
    cfg.setdefault("sources", env("CRATEDIG_SOURCES", DEFAULT_SOURCES))
    cfg.setdefault("history_path", env("CRATEDIG_HISTORY", "history.tsv"))
    return cfg


def load_history(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [ln.split("\t")[1] for ln in f if "\t" in ln]


def append_history(path: str, axis_idx: int, track: str) -> None:
    line = f"{dt.date.today().isoformat()}\t{track}\t{AXES[axis_idx]}\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def build_prompt(cfg: dict, axis_idx: int, history: list[str]) -> str:
    seen = "\n".join(f"- {t}" for t in history[-120:]) or "(ninguna todavia)"
    return (
        f"EJE DE DESCUBRIMIENTO DE HOY ({dt.date.today():%A}): {AXES[axis_idx]}.\n\n"
        f"Gusto base del usuario (solo como PUNTO DE PARTIDA, empuja hacia afuera): {cfg['taste']}.\n\n"
        f"Fuentes que debes priorizar (curacion humana, no algoritmos de plataforma): {cfg['sources']}.\n\n"
        "Ya se le han recomendado estas (NO las repitas):\n" f"{seen}\n\n"
        f"Elige UNA sola cancion real que encaje con el eje de hoy, que NO este en la lista, "
        f"y que no sea de lo mas mainstream. Responde SOLO con un objeto JSON valido en {cfg['language']} "
        "con estas claves exactas: artist, title, why (una frase), youtube (url de busqueda o video), "
        "bandcamp (url o cadena vacia). Nada de texto fuera del JSON, nada de enlaces de Spotify."
    )


def call_anthropic(cfg: dict, prompt: str) -> str:
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({
            "model": cfg["model"],
            "max_tokens": 400,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": prompt}],
        }).encode(),
        headers={
            "content-type": "application/json",
            "x-api-key": cfg["api_key"],
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    return data["content"][0]["text"]


def call_openai(cfg: dict, prompt: str) -> str:
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps({
            "model": cfg["model"],
            "max_tokens": 400,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt},
            ],
        }).encode(),
        headers={
            "content-type": "application/json",
            "authorization": f"Bearer {cfg['api_key']}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    return data["choices"][0]["message"]["content"]


def parse_pick(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1].lstrip("json").strip()
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])


def format_pick(p: dict) -> str:
    out = [f"\U0001F3B5 {p['artist']} — {p['title']}", p.get("why", "").strip()]
    if p.get("youtube"):
        out.append(f"\U0001F3AC {p['youtube']}")
    if p.get("bandcamp"):
        out.append(f"\U0001F4BF {p['bandcamp']}")
    return "\n".join(x for x in out if x)


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        sys.exit("Para --telegram define TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID.")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat, "text": text}).encode(),
        headers={"content-type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=30).read()


def main() -> None:
    ap = argparse.ArgumentParser(description="Descubrimiento musical anti-sesgo.")
    ap.add_argument("--config", help="Ruta a un TOML de config (opcional).")
    ap.add_argument("--dry-run", action="store_true", help="Imprime el prompt y sale, sin llamar al LLM.")
    ap.add_argument("--telegram", action="store_true", help="Entrega tambien por Telegram.")
    ap.add_argument("--day", type=int, help="Fuerza un dia de la semana (0=lunes..6=domingo) para probar ejes.")
    args = ap.parse_args()

    cfg = load_config(args.config)
    axis_idx = args.day if args.day is not None else dt.date.today().weekday()
    history = load_history(cfg["history_path"])
    prompt = build_prompt(cfg, axis_idx, history)

    if args.dry_run:
        print(f"[eje {axis_idx}] {AXES[axis_idx]}\n\n{prompt}")
        return

    if not cfg["api_key"]:
        sys.exit("Falta la API key (CRATEDIG_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY).")

    caller = call_anthropic if cfg["provider"] == "anthropic" else call_openai
    try:
        raw = caller(cfg, prompt)
    except urllib.error.HTTPError as e:
        sys.exit(f"Error del LLM ({e.code}): {e.read().decode()[:200]}")

    pick = parse_pick(raw)
    track = f"{pick['artist']} - {pick['title']}"
    append_history(cfg["history_path"], axis_idx, track)
    text = format_pick(pick)
    print(text)
    if args.telegram:
        send_telegram(text)


if __name__ == "__main__":
    main()
