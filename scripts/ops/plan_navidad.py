"""Plan automático del 25 al 28-dic-2026 (OK del usuario el 24-dic): exportación por partes de Polymarket
y medición de la recalibración de los equipos de baloncesto, sin pasar ningún día de 50.000 lecturas.
26-dic (OK del usuario): «estrellas-v2» el 27-dic, scripts/ops/stars_calibration.py (solo lectura, ~2.400
lecturas; intervalos por partido, tramos de P, lados ausentes de jugadores y Platt validado fuera de muestra).
Un estado guardado sin una tarea de initial_state la recibe al cargarlo (_load), pendiente.

Lo lanza .github/workflows/plan-navidad.yml (cron de GitHub varias veces al día; cada pasada hace solo lo
pendiente). Estado entre pasadas: artefacto «plan-navidad-estado» de la pasada anterior (nada en Firestore).

Subórdenes:
  plan       (SOLO_MEDIR=si: solo mide.) Mide el margen del día SIN gastar lecturas de documentos (Cloud Monitoring) y elige qué
             tareas caben. Escribe decision.json. Lecturas: solo los count() de las estimaciones
             (~1 por cada 1.000 entradas de índice).
  registrar  Anota el resultado de una tarea (ok/fallo) y, en Polymarket, el cursor del manifiesto.
  fin        Resumen; dice si la tarea programada debe desactivarse (nada pendiente, o 31-dic).

Margen: Google cuenta la cuota gratuita por día del Pacífico (empieza a las 08:00 UTC en invierno) y los
informes de este proyecto por día UTC: se comprueban LOS DOS días que contienen «ahora». Para cada uno,
previsto = lo leído ya en ese día + lo que suele leerse en las horas que le quedan (mediana hora a hora de
los días UTC completos desde PERFIL_DESDE, como mucho 7: antes del 24-dic el informe diario y la resolución
leían ~8.300 más; la hora en curso cuenta entera). Del perfil se quitan los tramos de lecturas puntuales:
EXCLUIR_FIJO (medición de ⭐ y parte 1 de Polymarket del 24-dic) y cada tarea de este plan (estado
«excluir»), para no contarlas como consumo normal. Margen = 50.000 −
reserva (2.500) − previsto. Una tarea entra solo si su estimación cabe en el margen que quede; si no, se
queda pendiente para otra pasada u otro día. No borra nada.
Log: solo números, fechas y nombres de tarea.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FREE_READS = 50_000
RESERVA = 2_500
PACIFIC = ZoneInfo("America/Los_Angeles")
ULTIMO_DIA = date(2026, 12, 31)        # tope duro: ese día se desactiva aunque quede algo
MAX_INTENTOS = 2
MAX_TOPE = 15_000
# estrellas-v2: las 10 colecciones de fichas y graduaciones enteras (count) + partidos de jugadores de
# fútbol de los días con fichas (el 24-dic fueron 1.894 en total) con holgura.
STARS_COLLS = ("match_previews", "match_preview_grades", "match_previews_cups", "match_preview_grades_cups",
               "match_previews_uefa", "match_preview_grades_uefa", "match_previews_women",
               "match_preview_grades_women", "match_previews_basket", "match_preview_grades_basket")
STARS_EXTRA = 1_500
METRIC = "firestore.googleapis.com/document/read_count"
PERFIL_DESDE = date(2026, 12, 24)
EXCLUIR_FIJO = [["2026-12-24T15:40:00+00:00", "2026-12-24T15:55:00+00:00"]]
PAD = timedelta(minutes=5)
BASKET_SOURCES = {"EUR": ("eur_games", None), "NBA": ("nba_games", None),
                  "ACB": ("hlb_games", ("league", "==", "ACB"))}


def initial_state() -> dict:
    items = [
        ("poly-precios-2", "poly_precios", "2026-12-25", {"tope": 8000}),
        ("basket-EUR", "basket", "2026-12-25", {"liga": "EUR"}),
        ("basket-ACB", "basket", "2026-12-25", {"liga": "ACB"}),
        ("poly-precios-3", "poly_precios", "2026-12-26", {"tope": 5000}),
        ("basket-NBA", "basket", "2026-12-26", {"liga": "NBA"}),
        ("poly-precios-4", "poly_precios", "2026-12-27", {"tope": 9000}),
        ("poly-mercados", "poly_mercados", "2026-12-28", {"tope": 12000}),
        ("estrellas-v2", "estrellas", "2026-12-27", {}),
    ]
    return {"version": 1, "corte": "2026-11-24", "poly_desde": "2026-10-29T15:25:34.414698+00:00",
            "poly_terminado": False,
            "items": [{"id": i, "tipo": t, "fecha": f, "estado": "pendiente", "intentos": 0, **extra}
                      for i, t, f, extra in items],
            "historial": []}


# ── Margen del día ─────────────────────────────────────────────────────────────────────────────────

def _excluded(t: datetime, excluir: list) -> bool:
    return any(datetime.fromisoformat(a) - PAD <= t <= datetime.fromisoformat(b) + PAD for a, b in excluir)


def hourly_profile(buckets: dict[datetime, float], today_utc: date, days: int = 7,
                   desde: date = PERFIL_DESDE, excluir: list | None = None) -> dict[int, float]:
    """{hora UTC: mediana de las lecturas de esa hora en los días UTC completos anteriores (como mucho
    `days`, ninguno antes de `desde`)}, sin los tramos de `excluir` ([inicio, fin] ISO)."""
    excluir = EXCLUIR_FIJO + list(excluir or [])
    first = max(desde, today_utc - timedelta(days=days))
    per_day: dict[date, dict[int, float]] = {}
    for t, v in buckets.items():
        d = t.date()
        if first <= d < today_utc and not _excluded(t, excluir):
            per_day.setdefault(d, {}).setdefault(t.hour, 0.0)
            per_day[d][t.hour] += v
    if not per_day:
        return {}
    return {h: statistics.median(per_day[d].get(h, 0.0) for d in per_day) for h in range(24)}


def window_projection(buckets: dict[datetime, float], profile: dict[int, float], start: datetime,
                      now: datetime) -> tuple[float, float]:
    """(leído ya en [start, now], previsto para lo que queda hasta start+24 h) de un día de cuota."""
    end = start + timedelta(hours=24)
    used = sum(v for t, v in buckets.items() if start <= t <= now)
    rest, h = 0.0, now.replace(minute=0, second=0, microsecond=0)
    while h < end:
        rest += profile.get(h.hour, 0.0)
        h += timedelta(hours=1)
    return used, rest


def quota_windows(now: datetime) -> dict[str, datetime]:
    """Inicio (UTC) del día UTC y del día del Pacífico que contienen `now`."""
    utc0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    loc = now.astimezone(PACIFIC)
    pac0 = loc.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return {"día UTC": utc0, "día del Pacífico": pac0}


def margin(buckets: dict[datetime, float], now: datetime, excluir: list | None = None) -> tuple[float, list[str]]:
    profile = hourly_profile(buckets, now.date(), excluir=excluir)
    if not profile:
        return 0.0, ["sin días completos para el perfil (o Cloud Monitoring sin datos): margen 0"]
    lines, worst = [], None
    for name, start in quota_windows(now).items():
        used, rest = window_projection(buckets, profile, start, now)
        m = FREE_READS - RESERVA - used - rest
        lines.append(f"{name} (desde {start:%Y-%m-%d %H:%M} UTC): leído {used:,.0f} · previsto resto {rest:,.0f} · "
                     f"margen {m:,.0f}".replace(",", "."))
        worst = m if worst is None else min(worst, m)
    lines.append(f"día normal según la mediana horaria: {sum(profile.values()):,.0f}".replace(",", "."))
    return max(0.0, worst), lines


def fetch_buckets(token: str, project: str, now: datetime, days: int = 8) -> dict[datetime, float]:
    """{inicio del tramo de 5 min (UTC): lecturas}, de Cloud Monitoring (no gasta lecturas de Firestore)."""
    end = now.replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % 5)
    start = (end - timedelta(days=days)).replace(hour=0, minute=0)
    api = f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
    out: dict[datetime, float] = {}
    page = ""
    while True:
        q = [("filter", f'metric.type="{METRIC}"'),
             ("interval.startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
             ("interval.endTime", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
             ("aggregation.alignmentPeriod", "300s"),
             ("aggregation.perSeriesAligner", "ALIGN_SUM"),
             ("aggregation.crossSeriesReducer", "REDUCE_SUM")] + ([("pageToken", page)] if page else [])
        req = urllib.request.Request(f"{api}?{urllib.parse.urlencode(q)}",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.load(r)
        for s in d.get("timeSeries", []):
            for p in s.get("points", []):
                v = p["value"]
                t_end = datetime.fromisoformat(p["interval"]["endTime"].replace("Z", "+00:00"))
                t = t_end - timedelta(minutes=5)
                out[t] = out.get(t, 0.0) + float(v.get("int64Value", v.get("doubleValue", 0)))
        page = d.get("nextPageToken", "")
        if not page:
            return out


# ── Selección ──────────────────────────────────────────────────────────────────────────────────────

def eligible(state: dict, today: date) -> list[dict]:
    """Pendientes con fecha ≤ hoy, en orden; de los precios de Polymarket solo el primero pendiente."""
    out, price_seen = [], False
    for it in state["items"]:
        if it["estado"] != "pendiente":
            continue
        if it["tipo"] == "poly_precios":
            if price_seen:
                continue
            price_seen = True
        if date.fromisoformat(it["fecha"]) <= today:
            out.append(it)
    return out


def select(items: list[dict], estimates: dict[str, int], available: float) -> tuple[list[dict], list[str]]:
    chosen, notes = [], []
    for it in items:
        est = estimates.get(it["id"])
        if est is None:
            notes.append(f"{it['id']}: sin estimación, no se lanza")
        elif est <= available:
            chosen.append(it)
            available -= est
            notes.append(f"{it['id']}: se lanza (~{est:,} lecturas; margen restante {available:,.0f})".replace(",", "."))
        else:
            notes.append(f"{it['id']}: NO cabe (~{est:,} > margen {available:,.0f}); queda pendiente".replace(",", "."))
    return chosen, notes


def register(state: dict, item_id: str, ok: bool, manifest: dict | None, today: date,
             tramo: list | None = None) -> str:
    it = next(i for i in state["items"] if i["id"] == item_id)
    it["intentos"] += 1
    if tramo:                                  # [inicio, fin] de la tarea: fuera del perfil de consumo normal
        state.setdefault("excluir", []).append(tramo)
    note = ""
    if ok:
        it["estado"] = "hecho"
        if it["tipo"] == "poly_precios" and manifest:
            ph = manifest.get("poly_price_history") or {}
            it["exportados"] = ph.get("exported")
            if ph.get("terminado"):
                state["poly_terminado"] = True
                for other in state["items"]:
                    if other["tipo"] == "poly_precios" and other["estado"] == "pendiente":
                        other["estado"] = "innecesario"
                note = "precios terminados"
            else:
                state["poly_desde"] = ph.get("ultimo_ts") or state["poly_desde"]
                left = int(ph.get("restantes_tras_esta_parte") or 0)
                if left and not any(o["tipo"] == "poly_precios" and o["estado"] == "pendiente"
                                    for o in state["items"]):
                    n = sum(1 for o in state["items"] if o["tipo"] == "poly_precios") + 2
                    new = {"id": f"poly-precios-{n}", "tipo": "poly_precios",
                           "fecha": (today + timedelta(days=1)).isoformat(), "estado": "pendiente",
                           "intentos": 0, "tope": min(MAX_TOPE, left + 200)}
                    idx = next(k for k, o in enumerate(state["items"]) if o["id"] == item_id) + 1
                    state["items"].insert(idx, new)
                    note = f"quedan {left}: añadida {new['id']} para mañana"
        elif it["tipo"] == "poly_mercados" and manifest:
            it["exportados"] = (manifest.get("poly_markets") or {}).get("exported")
    elif it["intentos"] >= MAX_INTENTOS:
        it["estado"] = "fallo"
        note = "segundo fallo: no se reintenta"
    state["historial"].append({"fecha": today.isoformat(), "id": item_id, "ok": ok, "nota": note})
    return note


def should_disable(state: dict, today: date) -> bool:
    return today >= ULTIMO_DIA or not any(i["estado"] == "pendiente" for i in state["items"])


# ── Órdenes ────────────────────────────────────────────────────────────────────────────────────────

def add_missing_items(state: dict) -> list[str]:
    """Tareas de initial_state que el estado guardado no tiene (añadidas después de empezar el plan)."""
    have = {i["id"] for i in state["items"]}
    new = [i for i in initial_state()["items"] if i["id"] not in have]
    state["items"] += new
    return [i["id"] for i in new]


def _load(path: str) -> dict:
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        added = add_missing_items(state)
        if added:
            print(f"tareas nuevas añadidas al estado: {added}")
        return state
    return initial_state()


def _save(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)


def _estimates(items: list[dict], state: dict) -> dict[str, int]:
    from google.cloud import firestore
    from google.cloud.firestore_v1.base_query import FieldFilter
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")

    def cnt(q) -> int:
        return int(q.count().get()[0][0].value)

    out = {}
    for it in items:
        if it["tipo"] == "poly_precios":
            out[it["id"]] = int(it["tope"]) + 50
        elif it["tipo"] == "poly_mercados":
            n = cnt(db.collection(f"{prefix}poly_markets"))
            it["tope"] = max(int(it["tope"]), min(MAX_TOPE, n + 300))
            out[it["id"]] = n + 50
        elif it["tipo"] == "basket":
            coll, where = BASKET_SOURCES[it["liga"]]
            q = db.collection(f"{prefix}{coll}")
            if where:
                q = q.where(filter=FieldFilter(*where))
            out[it["id"]] = int(cnt(q) * 1.02) + 50
        elif it["tipo"] == "estrellas":
            out[it["id"]] = sum(cnt(db.collection(f"{prefix}{c}")) for c in STARS_COLLS) + STARS_EXTRA
    return out


def cmd_plan(args) -> int:
    state = _load(args.estado)
    now = datetime.now(timezone.utc)
    today = now.date()
    items = eligible(state, today)
    decision = {"fecha": today.isoformat(), "lanzar": []}
    print(f"== Plan {now:%Y-%m-%d %H:%M} UTC · pendientes con fecha cumplida: {[i['id'] for i in items]}")
    solo_medir = os.environ.get("SOLO_MEDIR") == "si"     # lanzamiento manual de prueba: mide y no lanza nada
    if solo_medir:
        print("SOLO_MEDIR=si: se mide el margen y no se lanza nada")
    if items or solo_medir:
        try:
            buckets = fetch_buckets(os.environ["TOKEN"], os.environ.get("PROJECT", "prediction-intelligence"), now)
        except (urllib.error.URLError, KeyError, ValueError) as e:
            print(f"Cloud Monitoring no responde ({type(e).__name__}): hoy no se lanza nada")
            buckets = {}
        avail, lines = margin(buckets, now, state.get("excluir"))
        for ln in lines:
            print("  " + ln)
        if solo_medir:
            items = []
        estimates = _estimates(items, state) if avail > 0 and items else {}
        chosen, notes = select(items, estimates, avail)
        for ln in notes:
            print("  " + ln)
        for it in chosen:
            row = {"id": it["id"], "tipo": it["tipo"]}
            if it["tipo"] == "poly_precios":
                row.update(tope=it["tope"], desde=state["poly_desde"], corte=state["corte"])
            elif it["tipo"] == "poly_mercados":
                row.update(tope=it["tope"], corte=state["corte"])
            elif it["tipo"] == "basket":
                row.update(liga=it["liga"])
            decision["lanzar"].append(row)
    _save(args.estado, state)
    _save(args.decision, decision)
    return 0


def cmd_registrar(args) -> int:
    state = _load(args.estado)
    manifest = None
    if args.manifiesto and os.path.exists(args.manifiesto):
        with open(args.manifiesto, encoding="utf-8") as fh:
            manifest = json.load(fh)
    now = datetime.now(timezone.utc)
    tramo = [args.inicio, now.isoformat()] if args.inicio else None
    note = register(state, args.id, args.resultado == "ok", manifest, now.date(), tramo)
    print(f"{args.id}: {args.resultado}{' · ' + note if note else ''}")
    _save(args.estado, state)
    return 0


def cmd_fin(args) -> int:
    state = _load(args.estado)
    today = datetime.now(timezone.utc).date()
    print("== Estado del plan")
    for it in state["items"]:
        extra = f" · exportados {it['exportados']}" if it.get("exportados") is not None else ""
        print(f"  {it['id']:16} {it['fecha']}  {it['estado']} (intentos {it['intentos']}){extra}")
    print(f"  cursor de precios: {state['poly_desde']} · precios terminados: {'sí' if state['poly_terminado'] else 'no'}")
    off = should_disable(state, today)
    print(f"desactivar la tarea: {'sí' if off else 'no'}")
    if args.salida:
        with open(args.salida, "a", encoding="utf-8") as fh:
            fh.write(f"desactivar={'si' if off else 'no'}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("orden", choices=["plan", "registrar", "fin"])
    ap.add_argument("--estado", default="estado.json")
    ap.add_argument("--decision", default="decision.json")
    ap.add_argument("--id")
    ap.add_argument("--resultado", choices=["ok", "fallo"])
    ap.add_argument("--manifiesto")
    ap.add_argument("--inicio", help="ISO UTC del arranque de la tarea (para excluirla del perfil)")
    ap.add_argument("--salida")
    args = ap.parse_args(argv)
    return {"plan": cmd_plan, "registrar": cmd_registrar, "fin": cmd_fin}[args.orden](args)


if __name__ == "__main__":
    sys.exit(main())
