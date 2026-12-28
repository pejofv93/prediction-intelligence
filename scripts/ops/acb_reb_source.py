"""SOLO LECTURA (28-dic): ¿de dónde viene el sesgo de rebotes de la ACB (el modelo bp-v1 se queda corto:
P 50 % → 58 % real en el total)? Mira la fuente (hlb_games, Highlightly baloncesto, league = ACB):

  - qué nombres de estadística de rebotes manda Highlightly (displayName de raw_stats) y con qué frecuencia;
  - si el total guardado (reb) cuadra con ofensivos + defensivos, o lleva algo más (rebotes de equipo);
  - la media de rebotes por equipo y partido por temporada y por mes (¿cambia la definición o el nivel?);
  - la media de rebotes del rival no influye: se mira por equipo-partido.

Coste: una lectura por documento de hlb_games de la ACB (~1.150). No escribe nada.
Log: solo nombres de estadística, temporadas, meses y números (nada de equipos ni partidos).
"""
import os
import sys
from collections import Counter, defaultdict

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)


def _num(v):
    try:
        return float(str(v).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def analyse(docs: list[dict]) -> list[str]:
    out = []
    names = Counter()
    by_season = defaultdict(lambda: defaultdict(list))
    by_month = defaultdict(list)
    diffs = Counter()
    for d in docs:
        raw = d.get("raw_stats") or {}
        for side in ("home", "away"):
            for k in (raw.get(side) or {}):
                if "rebound" in str(k).lower():
                    names[str(k)] += 1
        if not d.get("complete"):
            continue
        season = str(d.get("season") or d.get("hl_season") or "?")
        month = str(d.get("date") or "")[:7]
        for side in ("home", "away"):
            b = d.get(side) or {}
            reb, oreb, dreb = b.get("reb"), b.get("oreb"), b.get("dreb")
            if reb is None:
                continue
            by_season[season]["reb"].append(reb)
            by_month[month].append(reb)
            if oreb is not None and dreb is not None:
                by_season[season]["oreb+dreb"].append(oreb + dreb)
                diffs[int(reb - oreb - dreb)] += 1
            # ¿el total crudo de Highlightly y otras claves con «team»?
            rs = (raw.get(side) or {})
            for k, v in rs.items():
                kl = str(k).lower()
                if "rebound" in kl and "team" in kl and _num(v) is not None:
                    by_season[season]["team_reb"].append(_num(v))
    out.append(f"Documentos: {len(docs)} · completos: {sum(1 for d in docs if d.get('complete'))}")
    out.append("\n== Nombres de estadística con «rebound» (lados que los traen)")
    for k, n in names.most_common():
        out.append(f"   {k}: {n}")
    out.append("\n== reb − (ofensivos + defensivos), por equipo-partido")
    for k in sorted(diffs):
        out.append(f"   {k:+d}: {diffs[k]}")
    out.append("\n== Media por equipo y partido, por temporada")
    for s in sorted(by_season):
        v = by_season[s]
        line = f"   {s}: n {len(v['reb'])} · reb {sum(v['reb']) / len(v['reb']):.2f}"
        if v["oreb+dreb"]:
            line += f" · of+def {sum(v['oreb+dreb']) / len(v['oreb+dreb']):.2f}"
        if v["team_reb"]:
            line += f" · de equipo {sum(v['team_reb']) / len(v['team_reb']):.2f} (n {len(v['team_reb'])})"
        out.append(line)
    out.append("\n== Media de reb por equipo y partido, por mes")
    for m in sorted(by_month):
        v = by_month[m]
        out.append(f"   {m}: n {len(v):4d} · {sum(v) / len(v):.2f}")
    return out


def main() -> int:
    from shared.firestore_client import iter_all
    docs = [d.to_dict() or {} for d in iter_all("hlb_games", where=("league", "==", "ACB"))]
    print(f"Lecturas de Firestore (aprox.): {len(docs)}")
    for line in analyse(docs):
        print(line)
    print("\nSin escribir nada (solo lectura).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
