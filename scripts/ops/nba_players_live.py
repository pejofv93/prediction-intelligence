"""Sección Jugadores (np-v1) de las fichas de la NBA, la Euroliga y la ACB (LEAGUE=NBA|EUR|ACB), calculada
en el runner de GitHub Actions. Euroliga (10-dic): sin listado de lesionados (no hay fuente); la fecha del
último partido de cada jugador lo deja ver.
ACB (18-dic): como la Euroliga, sin lesionados. Aquí NO se pide nada a allsportsapi2: el historial
lo baja acb_players_load.py (06:50 UTC, con lo que sobra de la cuota) a la caché acb-players-v1-.
Equipos: la ficha lleva el de Highlightly y el historial el de Sofascore → se unen por nombre
(nba_player_preview.acb_team_key).

Decisión del usuario (10-dic): el historial de jugadores NO va a Google Cloud (Firestore ya pasa de la
cuota gratuita): vive en la caché de GitHub Actions (la misma del backtest, CACHE_DIR). En cada pasada:
  1. baja de ESPN solo lo nuevo de la temporada en curso y la anterior (nba_player_backtest.fill_season);
  2. lee el listado de lesionados de ESPN (1 petición);
  3. lee las fichas de la NBA sin congelar de los próximos días (match_previews_basket, league = NBA);
  4. calcula la sección y la píldora y las AÑADE a cada ficha (update de np_players, np_pill,
     np_model_version, np_computed_at; no toca el resto ni el hash) solo si cambian.
Líneas φ y etiquetas: match_preview_metrics/np-v1-NBA_backtest. Sin ese documento no escribe nada (la
sección no está encendida). En DRY_RUN (por defecto) no escribe; si falta el documento, calcula el
backtest en memoria con la caché (prueba sin escribir).

Log: solo recuentos, peticiones y memoria. Con OUT_FILE escribe las secciones en ese fichero (el
workflow de prueba lo cifra antes de subirlo como artefacto: el repositorio es público).
Entorno: LEAGUE (NBA), CACHE_DIR, DRY_RUN (true|false), DIAS (ventana, 3), TIME_BUDGET_MIN (15), OUT_FILE.
"""
import json
import os
import sys
import time
import tracemalloc
from collections import Counter
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "ops"))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

import nba_player_backtest as nb  # noqa: E402
from analyzers import nba_player_preview as npp  # noqa: E402
from collectors import nba_espn as ne  # noqa: E402

PREVIEWS = "match_previews_basket"
METRICS = "match_preview_metrics"
FREEZE_BEFORE = timedelta(hours=2)      # = match_preview_store.FREEZE_BEFORE


def _parse(ts: str) -> datetime:
    d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def read_backtest(league: str = "NBA") -> dict:
    from shared.firestore_client import col
    snap = col(METRICS).document(npp.metrics_doc(league)).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def read_fichas(now: datetime, days: int, league: str = "NBA") -> list[tuple[str, dict]]:
    """[(id, ficha)] de la liga que empiezan entre ahora y now + days, sin congelar."""
    from google.cloud.firestore_v1.base_query import FieldFilter
    from shared.firestore_client import col
    q = (col(PREVIEWS).where(filter=FieldFilter("kickoff_utc", ">=", now.isoformat()))
         .where(filter=FieldFilter("kickoff_utc", "<=", (now + timedelta(days=days)).isoformat())))
    out = []
    for s in q.stream():
        d = s.to_dict() or {}
        if (d.get("league") or d.get("div")) == league and now < _parse(d["kickoff_utc"]) - FREEZE_BEFORE:
            out.append((s.id, d))
    return out


def write_updates(updates: dict) -> None:
    from shared.firestore_client import col, get_client
    client = get_client()
    items = list(updates.items())
    for i in range(0, len(items), 400):
        batch = client.batch()
        for doc_id, fields in items[i:i + 400]:
            batch.update(col(PREVIEWS).document(doc_id), fields)
        batch.commit()


def compute_sections(records: list[dict], fichas: list[tuple[str, dict]], phi: dict, labels: dict,
                     injuries: dict, counts: Counter) -> dict:
    """{id de ficha: (sección, píldora)} con el historial de la caché."""
    hist = npp.history_from(records)
    disp = npp.FixedPhi(phi)
    ids = npp.team_ids(records)
    acb_ids = npp.acb_team_ids(records)
    out = {}
    for fid, f in fichas:
        if (f.get("league") or f.get("div")) == "ACB":
            # La ficha lleva el equipo de Highlightly y el historial el de Sofascore: se unen por nombre.
            h, a = acb_ids.get(npp.acb_team_key(f.get("home_team"))), acb_ids.get(npp.acb_team_key(f.get("away_team")))
        else:
            h, a = ids.get(f.get("home_code")), ids.get(f.get("away_code"))
        if h is None or a is None:
            counts["equipo sin id en la caché"] += 1
            continue
        sec, pill = npp.ficha_players(hist, disp, labels, f.get("season") or cur_season(f.get("league") or "NBA", _parse(f["kickoff_utc"])),
                                      h, a, f.get("home_team") or f["home_code"], f.get("away_team") or f["away_code"],
                                      injuries, league=f.get("league") or f.get("div") or "NBA")
        counts["con sección" if sec else "sin jugadores"] += 1
        counts["con píldora"] += 1 if pill else 0
        out[fid] = (sec, pill)
    return out


def cur_season(league: str, now: datetime) -> str:
    if league == "ACB":
        from collectors import highlightly_basket as hb
        return hb.season_code(hb.current_season(now.date()))
    if league == "EUR":
        from collectors.basketball_collector import _eur_season_code
        return _eur_season_code(now)
    return ne.season_code(now.date())


def main() -> int:
    tracemalloc.start()
    now = datetime.now(timezone.utc)
    dry = os.environ.get("DRY_RUN", "true") != "false"
    league = os.environ.get("LEAGUE", "NBA")
    if league not in npp.LEAGUE_SEASONS:
        print(f"Liga sin modelo de jugadores: {league}")
        return 1
    cache = os.environ.get("CACHE_DIR", f"{league.lower()}_players_cache")
    days = int(os.environ.get("DIAS", "3"))
    deadline = time.monotonic() + float(os.environ.get("TIME_BUDGET_MIN", "15")) * 60
    counts: Counter = Counter()

    bt = read_backtest(league)
    if not bt and not dry:
        print(f"Sin {METRICS}/{npp.metrics_doc(league)}: la sección Jugadores ({league}) no está encendida. "
              "Nada que hacer.")
        return 0

    cur = cur_season(league, now)
    seasons = [npp.prev_season(cur), cur]
    req: Counter = Counter()
    records = []
    for s in seasons:
        records += list(nb.fill(league, cache, s, deadline, req).values())
    print(f"Peticiones ({league}, box scores): {dict(req)} · partidos en caché {len(records)}"
          + (" (ACB: aquí 0 peticiones; la caché la llena acb-players-load)" if league == "ACB" else ""))

    if bt:
        phi, labels = bt.get("phi") or {}, bt.get("labels") or {}
        print(f"Etiquetas y φ del backtest guardado ({bt.get('computed_at', '?')[:10]})")
    else:
        if league == "ACB" and nb.acb_pending(cache, now):
            print(f"Sin backtest guardado y recarga de la ACB sin terminar ({nb.acb_pending(cache, now)}): nada que probar.")
            return 0
        print("Sin backtest guardado: se calcula en memoria con la caché (prueba sin escribir)")
        allrec = []
        for s in npp.seasons_of(league)["all"]:
            allrec += list(nb.load_season(cache, s)[0].values())
        res = nb.compute(npp.games_rs(allrec), league)
        phi, labels = res["phi"], res["labels"]
    print(f"⭐: {sorted(mk for mk, v in labels.items() if v == npp.LABEL_EDGE_NAME)} · φ {phi}")

    injuries = {}
    if league == "NBA":
        inj_raw, code, _ = ne.http_get_json(npp.INJURIES_URL)
        injuries = npp.injuries_from_espn(inj_raw)
        print(f"Lesionados de ESPN: HTTP {code} · {Counter(injuries.values())}")

    fichas = read_fichas(now, days, league)
    print(f"Fichas de {league} sin congelar en {days} días: {len(fichas)}")
    sections = compute_sections(records, fichas, phi, labels, injuries, counts)

    updates = {}
    for fid, f in fichas:
        if fid not in sections:
            continue
        sec, pill = sections[fid]
        if f.get("np_players") == sec and f.get("np_pill") == pill:
            counts["sin cambios"] += 1
            continue
        updates[fid] = {"np_players": sec, "np_pill": pill, "np_model_version": npp.MODEL_VERSION,
                        "np_computed_at": now.isoformat()}
    counts["a escribir"] = len(updates)
    if not dry and updates:
        write_updates(updates)
        print(f"Escritas {len(updates)} fichas (solo los campos np_*).")
    else:
        print("Sin escribir nada." if dry else "Nada que cambiar.")
    print(f"Recuentos: {dict(counts)}")

    out_file = os.environ.get("OUT_FILE")
    if out_file:
        with open(out_file, "w", encoding="utf-8") as fh:
            for fid, f in fichas:
                sec, pill = sections.get(fid, (None, None))
                fh.write(f"\n== {f.get('date')} {f.get('home_team')} – {f.get('away_team')} ({fid})\n")
                fh.write(f"píldora: {json.dumps(pill, ensure_ascii=False)}\n")
                for side in ("home", "away"):
                    for p in (sec or {}).get(side) or []:
                        cells = " · ".join(f"{mk.split('_')[0]} +{v['line']} {v['p']:.0%}{'⭐' if v['edge'] else ''} (μ {v['mu']})"
                                           for mk, v in p["stats"].items())
                        fh.write(f"  [{side}] {p['name']} {p['exp_min']}' últ {p['last_date']}"
                                 f"{' DUDA' if p['doubt'] else ''}{' (muestra insuf.)' if p['low_sample'] else ''}: {cells}\n")
    peak = tracemalloc.get_traced_memory()[1] / 2 ** 20
    try:
        import resource                              # solo Linux (el runner)
        rss = f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MiB"
    except ImportError:
        rss = "—"
    print(f"Memoria: pico tracemalloc {peak:.0f} MiB · RSS máx. {rss} (runner, no Cloud Run)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
