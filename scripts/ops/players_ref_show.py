"""Prueba SIN ESCRIBIR de la sección Jugadores (pp-v1, SOLO referencia: sin ⭐ ni píldora) en las
fichas de Europa (Champions, Europa League, Conference) y de copa.

Partidos:
  Europa  hl_team_stats (grupo uefa) sin terminar, con hora y los dos ids, en la ventana.
  Copas   match_previews_state/cups (fixtures del listado de la pasada de copas) en la ventana. La
          pasada real solo hace ficha de los cruces entre dos equipos de la misma división principal:
          aquí salen todos los listados, marcando si tienen ficha guardada en match_previews_cups.
Ventana: desde ahora (o DESDE) DIAS días (por defecto 3, la de las pasadas).

Calcula la sección con el mismo código que usarían las pasadas (match_preview_players_ref.load_and_build)
y mide la memoria de esa carga (pico de tracemalloc y RSS máximo del proceso).
Lee hl_team_stats, match_previews_state, match_previews_cups, hl_match_players y hl_uefa_match_players.
0 escrituras en Firestore y 0 peticiones a Highlightly.

Log público: solo recuentos y memoria. Las secciones (equipos, jugadores, líneas) van a OUT_FILE, que el
workflow cifra con la clave pública que se le pasa antes de subirlo.
"""
import os
import sys
import time
import tracemalloc
from collections import Counter
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

from analyzers import match_preview_players_ref as pr  # noqa: E402
from analyzers import player_preview as pp  # noqa: E402

COMPS = ("CL", "EL", "ECL")
CUP_NAMES = {122477: "Copa del Rey", 39079: "FA Cup", 41632: "League Cup", 117371: "Coppa Italia",
             69715: "DFB-Pokal", 56950: "Coupe de France", 82480: "Taça de Portugal"}


def _parse(s: str) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def uefa_fixtures(docs: list[dict], lo: datetime, hi: datetime) -> list[dict]:
    out = []
    for d in docs:
        if d.get("finished") or d.get("comp") not in COMPS or not d.get("kickoff_utc"):
            continue
        if d.get("home_team_id") is None or d.get("away_team_id") is None:
            continue
        try:
            ko = _parse(d["kickoff_utc"])
        except (TypeError, ValueError):
            continue
        if lo <= ko <= hi:
            day = ko.date().isoformat()
            out.append({"match_id": f"{d['comp']}_{day}_{d['match_id']}", "date": day, "kickoff_utc": ko.isoformat(),
                        "group": d["comp"], "home": d.get("home_team"), "away": d.get("away_team"),
                        "home_id": d["home_team_id"], "away_id": d["away_team_id"]})
    return sorted(out, key=lambda f: (f["kickoff_utc"], f["group"], f["match_id"]))


def cup_fixtures(state: dict, lo: datetime, hi: datetime) -> list[dict]:
    out = []
    for f in state.get("fixtures") or []:
        try:
            ko = _parse(f["kickoff_utc"])
        except (KeyError, TypeError, ValueError):
            continue
        if lo <= ko <= hi and f.get("hl_home_id") is not None and f.get("hl_away_id") is not None:
            out.append({"match_id": f"{f.get('country')}_{f['date']}_{f['hl_match_id']}", "date": f["date"],
                        "kickoff_utc": ko.isoformat(), "group": CUP_NAMES.get(f.get("cup"), str(f.get("cup"))),
                        "home": f.get("hl_home"), "away": f.get("hl_away"),
                        "home_id": f["hl_home_id"], "away_id": f["hl_away_id"]})
    return sorted(out, key=lambda f: (f["kickoff_utc"], f["group"], f["match_id"]))


def section_text(f: dict, data: dict, has_preview: bool = True) -> list[str]:
    out = [f"\n== {f['kickoff_utc'][:16]} UTC · {f['group']} · {f['home']} – {f['away']} ({f['match_id']})"
           + ("" if has_preview else " · SIN FICHA de copa guardada")]
    if not data:
        out.append("   sin jugadores (ningún equipo con liga con box score)")
        return out
    for side, name in (("home", f["home"]), ("away", f["away"])):
        rows = data.get(side) or []
        div = data.get(f"{side}_div")
        if not rows:
            out.append(f"   {name}: sin jugadores" + (f" (liga {div}: nadie cumple la regla de «juega»)" if div else
                                                       " (sin liga con box score)"))
            continue
        out.append(f"   {name} (liga {div}):")
        for p in rows:
            cells = [f"{pp.STAT_NAMES[pp.MARKETS[mk][0]]} +{s['line']} {s['p']:.0%} (λ {s['lam']})"
                     for mk, s in p["stats"].items()]
            flag = " · muestra insuficiente" if p["low_sample"] else ""
            out.append(f"     {p['name']} · últ. {p['last_date']}{flag} · " + " · ".join(cells))
    return out


def main() -> int:
    from shared.firestore_client import col, iter_all
    out_file = os.environ.get("OUT_FILE") or "jugadores_ref.txt"
    dias = int(os.environ.get("DIAS") or 3)
    now = datetime.now(timezone.utc)
    lo = max(now, datetime.combine(date.fromisoformat(os.environ["DESDE"]), datetime.min.time(), timezone.utc)) \
        if os.environ.get("DESDE") else now
    hi = lo + timedelta(days=dias)

    udocs = [d.to_dict() or {} for d in iter_all("hl_team_stats", where=("group", "==", "uefa"))]
    eu = uefa_fixtures(udocs, lo, hi)
    del udocs
    snap = col("match_previews_state").document("cups").get()
    cups = cup_fixtures(snap.to_dict() or {} if snap.exists else {}, lo, hi)
    with_preview = set()
    if cups:
        from shared.firestore_client import get_client
        refs = [col("match_previews_cups").document(f["match_id"]) for f in cups]
        with_preview = {s.id for s in get_client().get_all(refs) if s.exists}
    print(f"Ventana {lo.isoformat()[:16]} → {hi.isoformat()[:16]} UTC · Europa: {len(eu)} partidos "
          f"{dict(Counter(f['group'] for f in eu))} · copas: {len(cups)} cruces listados "
          f"({len(with_preview)} con ficha guardada)")

    fixtures = eu + cups
    tracemalloc.start()
    t0 = time.time()
    counts_read = Counter()

    def read(coll, seasons):
        for d in pr._read_season_docs(coll, seasons):
            counts_read[coll] += 1
            yield d

    data = pr.load_and_build(fixtures, now, read=read)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    import resource                 # solo Linux (el runner)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"Lectura: {dict(counts_read)} docs · {time.time() - t0:.0f} s · memoria de la carga: pico "
          f"{peak / 2**20:.0f} MB (tracemalloc) · RSS máximo del proceso {rss:.0f} MB")
    print("Europa:", pr.summary_counts(eu, {k: v for k, v in data.items() if k in {f['match_id'] for f in eu}}))
    print("Copas: ", pr.summary_counts(cups, {k: v for k, v in data.items() if k in {f['match_id'] for f in cups}}))
    edge = sum(1 for v in data.values() for s in ("home", "away") for p in v.get(s) or []
               for st in p["stats"].values() if st["edge"])
    print(f"Celdas con ⭐ (deben ser 0): {edge}")

    lines = [f"Jugadores (solo referencia) — prueba sin escribir, {now.isoformat()}",
             f"Ventana {lo.isoformat()[:16]} → {hi.isoformat()[:16]} UTC",
             "Regla: titular en 2 de los 3 últimos partidos del equipo (liga + Europa si hay alineaciones "
             "cargadas) y jugó en el último; sus 3 últimas apariciones de liga con ese equipo. Hasta 5 por "
             "equipo, los de más remates esperados. Línea principal = la de % de más más cercano al 50 %."]
    lines.append("\n---- Europa ----")
    for f in eu:
        lines += section_text(f, data.get(f["match_id"]))
    lines.append("\n---- Copas ----")
    for f in cups:
        lines += section_text(f, data.get(f["match_id"]), f["match_id"] in with_preview)
    with open(out_file, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("Secciones en el fichero cifrado. Nada escrito en Firestore.")
    return 0 if edge == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
