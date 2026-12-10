"""Backtest walk-forward por día del modelo de jugadores de la NBA np-v1
(services/sports-agent/analyzers/nba_player_preview.py): puntos, rebotes, asistencias y triples.

Sin Firestore y sin Cloud Run (decisión del usuario, 10-dic: nada que aumente recursos o coste en
Google Cloud; Firestore ya pasa de la cuota gratuita en lecturas y tamaño): el box score por jugador
se baja de ESPN (público, sin clave) en el propio runner y se guarda en una caché de GitHub Actions
(CACHE_DIR, un .jsonl.gz por temporada + los días ya hechos), así cada pasada solo pide lo nuevo.
Peticiones: 1 scoreboard por día de temporada que no esté hecho y 1 summary por partido nuevo.

Por defecto SOLO LECTURA. Con CONFIRMAR=ESCRIBIR guarda SOLO match_preview_metrics/np-v1-NBA_backtest
(un documento: líneas, métricas agregadas y etiquetas por mercado).

Regla de ⭐ (la de la NBA, decisión del usuario del 28-nov): IC95 por partido de (Brier modelo −
Brier referencia) entero bajo 0 frente a LAS DOS referencias (media del jugador y media de su posición)
en todo el periodo evaluado (EVAL_SEASONS; N2023 de calentamiento) y, además, en RECENT_SEASONS juntas
diferencia media ≤ 0 frente a las dos.

Log: solo agregados (recuentos, peticiones, Brier, IC95, n por mercado y temporada).
Entorno: CACHE_DIR, SEASONS (por defecto las de nba_player_preview.SEASONS), TIME_BUDGET_MIN, CONFIRMAR.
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
    """({gid: registro}, estado {days_done, skipped})."""
    games_p, state_p = _paths(cache, season)
    games, state = {}, {"days_done": [], "skipped": []}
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
    json.dump({"days_done": sorted(set(state["days_done"])), "skipped": sorted(set(state["skipped"]))},
              open(state_p, "w", encoding="utf-8"))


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


def compute(games: list[dict]) -> dict:
    rows_p, rows_pos, counts, phi = npp.backtest_rows(games)
    if not rows_p:
        raise ValueError("sin filas evaluables")
    met_p, met_pos = market_metrics(rows_p), market_metrics(rows_pos)
    rec_p = [r for r in rows_p if r[0] in npp.RECENT_SEASONS]
    rec_pos = [r for r in rows_pos if r[0] in npp.RECENT_SEASONS]
    met_rp = market_metrics(rec_p) if rec_p else {}
    met_rpos = market_metrics(rec_pos) if rec_pos else {}
    labels = labels_from_backtest(met_p, met_pos, recent=(met_rp, met_rpos))
    report = [f"Partidos (fase regular): {len(games)} · por temporada "
              f"{dict(sorted(Counter(g['season'] for g in games).items()))}",
              f"Recuentos de jugadores: {counts}",
              f"φ final por estadística: {phi}",
              f"Evaluadas {list(npp.EVAL_SEASONS)} (calentamiento {list(npp.WARMUP_SEASONS)}) · filas {len(rows_p)}"]
    report += _table("[modelo frente a la media del jugador]", met_p)
    report += _table("[modelo frente a la media de su posición]", met_pos)
    report.append("Por temporada  mercado: partidos · frente al jugador: diferencia [IC95] · frente a la posición")
    for s in npp.EVAL_SEASONS:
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
    report += _table(f"[temporadas recientes juntas {list(npp.RECENT_SEASONS)}, frente al jugador]", met_rp)
    report += _table(f"[temporadas recientes juntas {list(npp.RECENT_SEASONS)}, frente a la posición]", met_rpos)
    report.append("Calibración del modelo (p media / frecuencia real por tramo)")
    report += _calib(rows_p)
    report.append("Etiquetas (IC95 entero bajo 0 frente a las dos referencias en todo el periodo; en las "
                  f"recientes juntas {list(npp.RECENT_SEASONS)} diferencia media ≤ 0 frente a las dos): {labels}")
    return {"labels": labels, "met_player": met_p, "met_pos": met_pos, "recent": (met_rp, met_rpos),
            "counts": counts, "phi": phi, "report": report, "n_rows": len(rows_p)}


def _slim(met: dict) -> dict:
    return {v["market"]: {f: v[f] for f in METRIC_FIELDS} for k, v in met.items() if k.endswith("|ALL")}


def backtest_doc(out: dict, now_iso: str) -> dict:
    """match_preview_metrics/np-v1-NBA_backtest: solo agregados (nada de jugadores ni equipos)."""
    return {"model_version": npp.MODEL_VERSION, "kind": "backtest", "group": "players", "league": npp.LEAGUE,
            "markets": dict(npp.MARKETS), "line_step": dict(npp.LINE_STEP), "phi": out["phi"],
            "labels": out["labels"], "eval_seasons": list(npp.EVAL_SEASONS),
            "recent_seasons": list(npp.RECENT_SEASONS),
            "metrics": {"vs_jugador": _slim(out["met_player"]), "vs_posicion": _slim(out["met_pos"])},
            "recent": {"vs_jugador": _slim(out["recent"][0]), "vs_posicion": _slim(out["recent"][1])},
            "rule": "IC95 bajo 0 frente a la media del jugador y a la de su posición en todo el periodo; "
                    "en recent_seasons juntas diferencia media ≤ 0 frente a las dos",
            "computed_at": now_iso}


def main() -> int:
    cache = os.environ.get("CACHE_DIR", "nba_players_cache")
    seasons = [s for s in os.environ.get("SEASONS", ",".join(npp.SEASONS)).split(",") if s.strip()]
    budget = float(os.environ.get("TIME_BUDGET_MIN", "300")) * 60
    deadline = time.monotonic() + budget
    counters: Counter = Counter()
    records = []
    for s in seasons:
        recs = fill_season(cache, s.strip(), deadline, counters)
        print(f"{s}: {len(recs)} partidos en caché")
        records += list(recs.values())
    print(f"Peticiones a ESPN en esta pasada: {dict(counters)}")
    if counters.get("días sin tiempo"):
        print("Sin tiempo para bajar todo: la caché guarda lo hecho; relanzar para seguir. Sin backtest.")
        return 0
    games = npp.games_rs(records)
    try:
        out = compute(games)
    except ValueError as e:
        print(f"No se puede evaluar: {e}")
        return 1
    for line in out["report"]:
        print(line)
    stars = sorted(mk for mk, lab in out["labels"].items() if lab == LABEL_EDGE)
    print(f"\n⭐ ({LABEL_EDGE}): {stars}")
    if os.environ.get("CONFIRMAR") == "ESCRIBIR":
        from shared.firestore_client import col
        col("match_preview_metrics").document(npp.METRICS_DOC).set(
            backtest_doc(out, datetime.now(timezone.utc).isoformat()))
        print(f"\nEscrito match_preview_metrics/{npp.METRICS_DOC}.")
    else:
        print("\nSin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
