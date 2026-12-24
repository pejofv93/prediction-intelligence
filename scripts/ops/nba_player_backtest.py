"""Backtest walk-forward por día del modelo de jugadores np-v1 de la NBA, la Euroliga y la ACB (LEAGUE=NBA|EUR|ACB)
(services/sports-agent/analyzers/nba_player_preview.py): puntos, rebotes, asistencias y triples.

Sin Firestore y sin Cloud Run (decisión del usuario, 10-dic: nada que aumente recursos o coste en
Google Cloud; Firestore ya pasa de la cuota gratuita en lecturas y tamaño): el box score por jugador
se baja de ESPN (público, sin clave) en el propio runner y se guarda en una caché de GitHub Actions
(CACHE_DIR, un .jsonl.gz por temporada + los días ya hechos), así cada pasada solo pide lo nuevo.
Peticiones: 1 scoreboard por día de temporada que no esté hecho y 1 summary por partido nuevo.

Euroliga (10-dic): boxscore de live.euroleague.net (sin clave; corta a ~75 seguidas con 429 y
Retry-After ≈ 300 s, que se respeta), calendario del feed de la Euroliga y posiciones de
api-live.euroleague.net (1 petición por temporada). Caché propia (otro CACHE_DIR).

ACB (18-dic): 0 peticiones aquí; lee la caché que llena acb_players_load.py (allsportsapi2) y no
calcula nada hasta que la recarga de las temporadas pasadas esté completa.

Por defecto SOLO LECTURA. Con CONFIRMAR=ESCRIBIR guarda SOLO match_preview_metrics/np-v1-{liga}_backtest
(un documento: líneas, métricas agregadas y etiquetas por mercado).

Regla de ⭐ (la de la NBA, decisión del usuario del 28-nov): IC95 por partido de (Brier modelo −
Brier referencia) entero bajo 0 frente a LAS DOS referencias (media del jugador y media de su posición)
en todo el periodo evaluado (EVAL_SEASONS; N2023 de calentamiento) y, además, en RECENT_SEASONS juntas
diferencia media ≤ 0 frente a las dos.

Log: solo agregados (recuentos, peticiones, Brier, IC95, n por mercado y temporada).
Entorno: LEAGUE (NBA), CACHE_DIR, SEASONS (por defecto las de la liga), TIME_BUDGET_MIN, CONFIRMAR,
RECALIB (si = informe de recalibración walk-forward, recalib_wf.py; solo lectura).
"""
import gzip
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

from analyzers import nba_player_preview as npp  # noqa: E402
from analyzers.basket_preview import labels_from_backtest  # noqa: E402
from analyzers.match_preview import LABEL_EDGE, market_metrics  # noqa: E402
from collectors import nba_espn as ne  # noqa: E402

METRIC_FIELDS = ("market", "n_matches", "n_lines", "brier_league", "brier_model", "delta", "ci_lo", "ci_hi",
                 "ci_label")
SLEEP_S = 0.3
# Motivos que no cambian al repetir (el partido no se vuelve a pedir)
FINAL_SKIPS = {"sin_local_visitante", "sin_box_score_de_jugadores", "box_score_vacio"}


# ── Caché ──────────────────────────────────────────────────────────────────────

def _paths(cache: str, season: str) -> tuple[str, str]:
    return os.path.join(cache, f"{season}.jsonl.gz"), os.path.join(cache, f"{season}.state.json")


def load_season(cache: str, season: str) -> tuple[dict, dict]:
    """({gid: registro}, estado {days_done, skipped, complete})."""
    games_p, state_p = _paths(cache, season)
    games, state = {}, {"days_done": [], "skipped": [], "complete": False}
    if os.path.exists(games_p):
        with gzip.open(games_p, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    g = json.loads(line)
                    games[g["gid"]] = g
    if os.path.exists(state_p):
        state.update(json.load(open(state_p, encoding="utf-8")))
    return games, state


def save_season(cache: str, season: str, games: dict, state: dict) -> None:
    os.makedirs(cache, exist_ok=True)
    games_p, state_p = _paths(cache, season)
    tmp = games_p + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for gid in sorted(games):
            f.write(json.dumps(games[gid], ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, games_p)
    json.dump({"days_done": sorted(set(state.get("days_done") or [])), "skipped": sorted(set(state["skipped"])),
               "complete": bool(state.get("complete"))}, open(state_p, "w", encoding="utf-8"))


# ── Descarga ───────────────────────────────────────────────────────────────────

def fill_season(cache: str, season: str, deadline: float, counters: Counter, fetch=None,
                today=None, sleep=time.sleep) -> dict:
    """Pide lo que falta de la temporada (días no hechos) y guarda la caché. Devuelve los registros."""
    fetch = fetch or ne.http_get_json
    today = today or datetime.now(timezone.utc).date()
    games, state = load_season(cache, season)
    done, skipped = set(state["days_done"]), set(state["skipped"])
    days = [d for d in ne.season_days(season, today - timedelta(days=1)) if d not in done]
    for i, day in enumerate(days):
        if time.monotonic() > deadline:
            counters["días sin tiempo"] += len(days) - i
            break
        sb, _, _ = fetch(ne.SCOREBOARD_URL.format(day=day))
        counters["scoreboard"] += 1
        if sb is None or not isinstance(sb.get("events"), list):
            counters["errores http"] += 1
            continue
        events = [e for e in ne.events_from_scoreboard(sb) if ne.wanted(e)]
        complete = True
        for ev in events:
            if ev["status"] in ne._NOT_PLAYED or ev["id"] in games or ev["id"] in skipped:
                continue
            if not ev["completed"]:
                complete = False
                continue
            sm, _, _ = fetch(ne.SUMMARY_URL.format(event=ev["id"]))
            counters["summary"] += 1
            if sm is None:
                counters["errores http"] += 1
                complete = False
                continue
            rec, why = npp.game_from_summary(sm, ev["id"], day, season)
            if rec is None:
                counters[f"saltado {why}"] += 1
                if why in FINAL_SKIPS:
                    skipped.add(ev["id"])
                else:
                    complete = False
                continue
            games[ev["id"]] = rec
            sleep(SLEEP_S)
        if complete:
            done.add(day)
        sleep(SLEEP_S)
        if i % 20 == 19:
            save_season(cache, season, games, {"days_done": done, "skipped": skipped})
    save_season(cache, season, games, {"days_done": done, "skipped": skipped})
    return games


EUR_FINAL_SKIPS = {"boxscore_sin_equipos", "puntos_no_cuadran", "sin_codigo_o_fecha", "box_score_vacio"}
EUR_MAX_429 = 2


def _eur_feed(season: str) -> list[dict]:
    from collectors.basketball_collector import _fetch_eur_season_games
    return _fetch_eur_season_games(season)


def _eur_get(url: str):
    """(json|None, segundos de espera si 429|None)."""
    from collectors.euroleague_boxscores import _http_get_box
    return _http_get_box(url)


def fill_season_eur(cache: str, season: str, deadline: float, counters: Counter, fetch_feed=None, fetch=None,
                    sleep=time.sleep) -> dict:
    """Euroliga: pide los boxscores de los partidos terminados del feed que falten (y las posiciones de
    la temporada, 1 petición por pasada mientras no esté completa). Una temporada completa (todos sus
    partidos terminados y en caché o descartados) ya no pide nada."""
    from collectors.euroleague_boxscores import BOXSCORE_URL
    fetch_feed, fetch = fetch_feed or _eur_feed, fetch or _eur_get
    games, state = load_season(cache, season)
    if state.get("complete"):
        return games
    feed = fetch_feed(season) or []
    counters["feed"] += 1
    if not feed:
        counters["errores http"] += 1
        return games
    pos_p = os.path.join(cache, f"{season}.pos.json")
    positions = json.load(open(pos_p, encoding="utf-8")) if os.path.exists(pos_p) else {}
    data, _ = fetch(npp.EUR_PEOPLE_URL.format(season=season))
    counters["posiciones"] += 1
    if data:
        positions.update(npp.eur_positions(data))
        os.makedirs(cache, exist_ok=True)
        json.dump(positions, open(pos_p, "w", encoding="utf-8"))
    skipped = set(state["skipped"])
    done = [g for g in feed if str(g.get("status") or "").lower() == "result"]
    todo = [g for g in done if str(g.get("code")) not in games and str(g.get("code")) not in skipped]
    out_of_time = False
    for i, g in enumerate(todo):
        if time.monotonic() > deadline:
            counters["partidos sin tiempo"] += len(todo) - i
            out_of_time = True
            break
        box = None
        for _ in range(EUR_MAX_429 + 1):
            box, wait = fetch(BOXSCORE_URL.format(code=g.get("code"), season=season))
            counters["boxscore"] += 1
            if wait is None:
                break
            counters["429"] += 1
            box = None
            if time.monotonic() + wait > deadline:
                break
            sleep(wait)
        if box is None:
            counters["errores http"] += 1
            continue
        rec, why = npp.game_from_eur(g, box, positions)
        if rec is None:
            counters[f"saltado {why}"] += 1
            if why in EUR_FINAL_SKIPS:
                skipped.add(str(g.get("code")))
            continue
        counters["sin posición"] += sum(1 for s in ("home", "away") for p in rec[s]["players"] if not p["pos"])
        games[rec["gid"]] = rec
        sleep(0.25)
        if i % 20 == 19:
            save_season(cache, season, games, {"skipped": skipped})
    complete = (not out_of_time and len(done) == len(feed)
                and all(str(g.get("code")) in games or str(g.get("code")) in skipped for g in done))
    save_season(cache, season, games, {"skipped": skipped, "complete": complete})
    return games


def load_season_acb(cache: str, season: str, deadline: float, counters: Counter) -> dict:
    """ACB (18-dic): aquí no se pide nada. El historial lo baja solo acb_players_load.py (06:50 UTC,
    con lo que sobra de la cuota de allsportsapi2 tras la recogida de Europa); esto lee la caché."""
    return load_season(cache, season)[0]


def acb_pending(cache: str, now=None) -> list[str]:
    """Temporadas pasadas de la ACB que la recarga aún no ha completado (la actual nunca lo está)."""
    now = now or datetime.now(timezone.utc)
    cur = f"A{now.year if now.month >= 8 else now.year - 1}"
    return [s for s in npp.seasons_of("ACB")["all"] if s != cur and not load_season(cache, s)[1].get("complete")]


def fill(league: str, cache: str, season: str, deadline: float, counters: Counter) -> dict:
    fn = {"EUR": fill_season_eur, "ACB": load_season_acb}.get(league, fill_season)
    return fn(cache, season, deadline, counters)


# ── Backtest ───────────────────────────────────────────────────────────────────

def _table(title: str, met: dict) -> list[str]:
    out = [title + "  mercado: partidos · líneas · Brier ref · Brier modelo · diferencia [IC95] · etiqueta"]
    for k, v in sorted(met.items()):
        if not k.endswith("|ALL"):
            continue
        ci = f"[{v['ci_lo']:+.4f}, {v['ci_hi']:+.4f}]" if v["ci_lo"] is not None else "[—]"
        out.append(f"  {v['market']}: {v['n_matches']} · {v['n_lines']} · {v['brier_league']:.4f} · "
                   f"{v['brier_model']:.4f} · {v['delta']:+.4f} {ci} · {v['ci_label']}")
    return out


def _calib(rows: list[tuple]) -> list[str]:
    """Calibración del modelo por mercado en 5 tramos: p media frente a frecuencia real."""
    out = []
    for mk in npp.MARKETS:
        sub = [r for r in rows if r[2] == mk]
        cells = []
        for lo in (0.0, 0.2, 0.4, 0.6, 0.8):
            b = [r for r in sub if lo <= r[6] < lo + 0.2 or (lo == 0.8 and r[6] == 1.0)]
            if b:
                cells.append(f"{lo:.1f}-{lo + 0.2:.1f}: {sum(r[6] for r in b) / len(b):.2f}/"
                             f"{sum(r[4] for r in b) / len(b):.2f} (n {len(b)})")
        out.append(f"  {mk}: " + " · ".join(cells))
    return out


def compute(games: list[dict], league: str = "NBA") -> dict:
    cfg = npp.seasons_of(league)
    rows_p, rows_pos, counts, phi = npp.backtest_rows(games, cfg["eval"], league)
    if not rows_p:
        raise ValueError("sin filas evaluables")
    met_p, met_pos = market_metrics(rows_p), market_metrics(rows_pos)
    rec_p = [r for r in rows_p if r[0] in cfg["recent"]]
    rec_pos = [r for r in rows_pos if r[0] in cfg["recent"]]
    met_rp = market_metrics(rec_p) if rec_p else {}
    met_rpos = market_metrics(rec_pos) if rec_pos else {}
    labels = labels_from_backtest(met_p, met_pos, recent=(met_rp, met_rpos))
    report = [f"Partidos (fase regular): {len(games)} · por temporada "
              f"{dict(sorted(Counter(g['season'] for g in games).items()))}",
              f"Recuentos de jugadores: {counts}",
              f"φ final por estadística: {phi}",
              f"Evaluadas {list(cfg['eval'])} (calentamiento {list(cfg['warmup'])}) · filas {len(rows_p)}"]
    report += _table("[modelo frente a la media del jugador]", met_p)
    report += _table("[modelo frente a la media de su posición]", met_pos)
    report.append("Por temporada  mercado: partidos · frente al jugador: diferencia [IC95] · frente a la posición")
    for s in cfg["eval"]:
        sp = [r for r in rows_p if r[0] == s]
        if not sp:
            continue
        a, b = market_metrics(sp), market_metrics([r for r in rows_pos if r[0] == s])
        report.append(f" {s}:")
        for mk in npp.MARKETS:
            x, y = a.get(f"{mk}|ALL"), b.get(f"{mk}|ALL")
            if x and y and x["ci_lo"] is not None and y["ci_lo"] is not None:
                report.append(f"  {mk}: {x['n_matches']} · {x['delta']:+.4f} [{x['ci_lo']:+.4f}, {x['ci_hi']:+.4f}] "
                              f"{x['ci_label']} · {y['delta']:+.4f} [{y['ci_lo']:+.4f}, {y['ci_hi']:+.4f}] {y['ci_label']}")
    report += _table(f"[temporadas recientes juntas {list(cfg['recent'])}, frente al jugador]", met_rp)
    report += _table(f"[temporadas recientes juntas {list(cfg['recent'])}, frente a la posición]", met_rpos)
    report.append("Calibración del modelo (p media / frecuencia real por tramo)")
    report += _calib(rows_p)
    if os.environ.get("RECALIB") == "si":
        # 24-dic: medición de la recalibración walk-forward (solo informe; no cambia etiquetas ni fichas).
        import recalib_wf as rw
        key = lambda r: r[2]  # noqa: E731  (mercado)
        report += rw.report(f"Recalibración walk-forward {league} · jugadores (todas las líneas; «liga» = media del jugador)",
                            rw.walk_forward(rows_p, key), rw.final_params(rows_p, key))
    report.append("Etiquetas (IC95 entero bajo 0 frente a las dos referencias en todo el periodo; en las "
                  f"recientes juntas {list(cfg['recent'])} diferencia media ≤ 0 frente a las dos): {labels}")
    return {"league": league, "labels": labels, "met_player": met_p, "met_pos": met_pos, "recent": (met_rp, met_rpos),
            "counts": counts, "phi": phi, "report": report, "n_rows": len(rows_p)}


def _slim(met: dict) -> dict:
    return {v["market"]: {f: v[f] for f in METRIC_FIELDS} for k, v in met.items() if k.endswith("|ALL")}


def backtest_doc(out: dict, now_iso: str) -> dict:
    """match_preview_metrics/np-v1-{liga}_backtest: solo agregados (nada de jugadores ni equipos)."""
    cfg = npp.seasons_of(out.get("league", "NBA"))
    return {"model_version": npp.MODEL_VERSION, "kind": "backtest", "group": "players",
            "league": out.get("league", "NBA"),
            "markets": dict(npp.MARKETS), "line_step": dict(npp.LINE_STEP), "phi": out["phi"],
            "labels": out["labels"], "eval_seasons": list(cfg["eval"]),
            "recent_seasons": list(cfg["recent"]),
            "metrics": {"vs_jugador": _slim(out["met_player"]), "vs_posicion": _slim(out["met_pos"])},
            "recent": {"vs_jugador": _slim(out["recent"][0]), "vs_posicion": _slim(out["recent"][1])},
            "rule": "IC95 bajo 0 frente a la media del jugador y a la de su posición en todo el periodo; "
                    "en recent_seasons juntas diferencia media ≤ 0 frente a las dos",
            "computed_at": now_iso}


def main() -> int:
    league = os.environ.get("LEAGUE", "NBA")
    if league not in npp.LEAGUE_SEASONS:
        print(f"Liga sin modelo de jugadores: {league}")
        return 1
    cache = os.environ.get("CACHE_DIR", f"{league.lower()}_players_cache")
    seasons = [s for s in os.environ.get("SEASONS", ",".join(npp.seasons_of(league)["all"])).split(",") if s.strip()]
    budget = float(os.environ.get("TIME_BUDGET_MIN", "300")) * 60
    deadline = time.monotonic() + budget
    counters: Counter = Counter()
    if league == "ACB" and acb_pending(cache):
        print(f"Recarga de la ACB sin terminar (faltan {acb_pending(cache)}; la hace acb-players-load a las "
              "06:50 UTC): sin backtest.")
        return 0
    records = []
    for s in seasons:
        recs = fill(league, cache, s.strip(), deadline, counters)
        print(f"{s}: {len(recs)} partidos en caché")
        records += list(recs.values())
    print(f"Peticiones en esta pasada ({league}): {dict(counters)}")
    if counters.get("días sin tiempo") or counters.get("partidos sin tiempo"):
        print("Sin tiempo para bajar todo: la caché guarda lo hecho; relanzar para seguir. Sin backtest.")
        return 0
    games = npp.games_rs(records)
    try:
        out = compute(games, league)
    except ValueError as e:
        print(f"No se puede evaluar: {e}")
        return 1
    for line in out["report"]:
        print(line)
    stars = sorted(mk for mk, lab in out["labels"].items() if lab == LABEL_EDGE)
    print(f"\n⭐ ({LABEL_EDGE}): {stars}")
    if os.environ.get("CONFIRMAR") == "ESCRIBIR":
        from shared.firestore_client import col
        col("match_preview_metrics").document(npp.metrics_doc(league)).set(
            backtest_doc(out, datetime.now(timezone.utc).isoformat()))
        print(f"\nEscrito match_preview_metrics/{npp.metrics_doc(league)}.")
    else:
        print("\nSin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
