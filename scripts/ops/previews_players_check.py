"""SOLO LECTURA. Fichas de liga (match_previews) con fecha entre DESDE y HASTA: por liga, cuántas
llevan la sección de jugadores (pp_players), cuántas tienen al menos un jugador con cada mercado
nuevo (marca o asiste, tarjeta, faltas cometidas, faltas recibidas, paradas), si llevan píldora de
jugador y las mitades (1ª/2ª parte) en la ficha. Una consulta por rango de fecha: lee solo esas
fichas (≈ 1 lectura por ficha). Log público: solo recuentos por liga (nada de equipos ni
jugadores). No escribe nada.
"""
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402

from shared.firestore_client import col  # noqa: E402

MARKETS = (("ga_player", "marca o asiste"), ("cards_player", "tarjeta"),
           ("fouls_c_player", "faltas cometidas"), ("fouls_d_player", "faltas recibidas"),
           ("saves_player", "paradas"))
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def summarize(docs) -> dict:
    out: dict = defaultdict(Counter)
    for d in docs:
        div = d.get("div") or "?"
        c = out[div if re.match(r"^[A-Z0-9]{2,4}$", div) else "?"]
        c["fichas"] += 1
        stats = d.get("stats") or {}
        if all((stats.get(k) or {}).get("available") for k in ("ht_goals", "h2_goals")):
            c["mitades"] += 1
        if d.get("player_pill"):
            c["píldora jugador"] += 1
        pp = d.get("pp_players") or {}
        sides = [pp.get("home") or [], pp.get("away") or []]
        if not any(sides):
            c["sin jugadores"] += 1
            continue
        c["con jugadores"] += 1
        if not all(sides):
            c["jugadores de un solo equipo"] += 1
        players = [p for side in sides for p in side]
        for mk, label in MARKETS:
            if any(mk in (p.get("stats") or {}) for p in players):
                c[label] += 1
    return out


def main() -> int:
    since, until = os.environ.get("DESDE", ""), os.environ.get("HASTA", "")
    if not (DATE.match(since) and DATE.match(until)):
        print("DESDE/HASTA inválidos (AAAA-MM-DD)")
        return 1
    q = (col("match_previews").where(filter=FieldFilter("date", ">=", since))
         .where(filter=FieldFilter("date", "<=", until)))
    docs = [s.to_dict() or {} for s in q.stream()]
    print(f"Fichas de liga con fecha {since} … {until}: {len(docs)} (≈{len(docs)} lecturas)")
    cols = ["fichas", "mitades", "con jugadores", "sin jugadores", "jugadores de un solo equipo",
            "píldora jugador"] + [label for _, label in MARKETS]
    res = summarize(docs)
    print("  liga  " + " · ".join(cols))
    total = Counter()
    for div in sorted(res):
        total.update(res[div])
        print(f"  {div:5} " + " · ".join(str(res[div][k]) for k in cols))
    print("  TOTAL " + " · ".join(str(total[k]) for k in cols))
    return 0


if __name__ == "__main__":
    sys.exit(main())
