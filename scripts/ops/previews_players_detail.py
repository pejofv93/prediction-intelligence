"""SOLO LECTURA. Detalle de las fichas de liga de DIVS entre DESDE y HASTA que salieron sin jugadores
o con jugadores pero sin algún mercado nuevo: partido, equipos, nº de jugadores por lado, mercados
de cada jugador, última fecha con datos y si va con muestra baja. Lee solo esas ligas y fechas (una
consulta por liga: ≈ 1 lectura por ficha). El detalle (con nombres) va a OUT_FILE, que el workflow
cifra; al log público solo salen recuentos. No escribe nada.
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402

from shared.firestore_client import col  # noqa: E402

NEW = ("ga_player", "cards_player", "fouls_c_player", "fouls_d_player", "saves_player")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def main() -> int:
    since, until = os.environ.get("DESDE", ""), os.environ.get("HASTA", "")
    divs = [d for d in os.environ.get("DIVS", "").split(",") if re.match(r"^[A-Z0-9]{2,4}$", d)]
    if not (DATE.match(since) and DATE.match(until) and divs):
        print("DESDE/HASTA/DIVS inválidos")
        return 1
    lines, n_read, n_out = [], 0, 0
    for div in divs:
        # match_id = "<liga>_<AAAA-MM-DD>_<equipos>": un rango sobre un solo campo (sin índice compuesto).
        q = (col("match_previews").where(filter=FieldFilter("match_id", ">=", f"{div}_{since}"))
             .where(filter=FieldFilter("match_id", "<", f"{div}_{until}~")))
        for s in q.stream():
            n_read += 1
            d = s.to_dict() or {}
            pp = d.get("pp_players") or {}
            sides = {k: pp.get(k) or [] for k in ("home", "away")}
            players = [p for v in sides.values() for p in v]
            missing = [mk for mk in NEW if not any(mk in (p.get("stats") or {}) for p in players)]
            if players and not missing:
                continue
            n_out += 1
            lines.append(f"== {d.get('match_id')} · {d.get('home_team')} vs {d.get('away_team')} · "
                         f"fuente {d.get('source')} · computed_at {s.to_dict().get('computed_at')}")
            lines.append(f"   jugadores: casa {len(sides['home'])} · fuera {len(sides['away'])} · "
                         f"píldora {'sí' if d.get('player_pill') else 'no'} · faltan {missing}")
            for side, ps in sides.items():
                for p in ps:
                    lines.append(f"   {side}: {p.get('name')} · última {p.get('last_date')} · "
                                 f"muestra baja {p.get('low_sample')} · {sorted((p.get('stats') or {}).keys())}")
    out = os.environ.get("OUT_FILE")
    if out:
        open(out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"Fichas leídas: {n_read} · sin jugadores o sin algún mercado nuevo: {n_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
