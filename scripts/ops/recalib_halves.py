"""SOLO LECTURA (24-dic, pedido del usuario): recalibración walk-forward de las mitades de fútbol
(goles en la 1ª y en la 2ª parte, mp-v1) con el MISMO backtest que /run-match-preview-backtest only=half
(temporada anterior completa + lo jugado de la actual, CSV de football-data.co.uk). 0 lecturas de
Firestore (el workflow no tiene credenciales de GCP), 0 escrituras. Informe: recalib_wf.report por
mercado (estadística y equipo/total, todas las ligas juntas) y por mercado y liga; después, lo mismo con
la corrección solo del tramo 0,6-0,7 (recalib_wf.band_fit / band_apply).
Log: solo agregados.
"""
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))
sys.path.insert(0, ROOT)

from analyzers import match_preview as mp  # noqa: E402
from analyzers import match_preview_store as mps  # noqa: E402
import recalib_wf as rw  # noqa: E402


async def load(cur: str) -> tuple[list[dict], list[str]]:
    season = mp.prev_season(cur)
    older, f1 = await mps.load_matches(season)
    newer, f2 = await mps.load_matches(cur)
    seen, matches = set(), []
    for m in older + newer:
        key = (m["div"], m["season"], m["date"], m["home"], m["away"])
        if key not in seen:
            seen.add(key)
            matches.append(m)
    return matches, sorted(set(f1 + f2))


def main() -> int:
    cur = mps._season_now(mps._now())
    matches, failed = asyncio.run(load(cur))
    if failed:
        print(f"faltan CSV: {failed} — no se calcula con datos parciales")
        return 1
    seasons = (mp.prev_season(cur), cur)
    rows = mp.backtest_rows(mp.History(matches), seasons, stats_keys=mp.HALF_STATS)
    print(f"Temporadas {list(seasons)} · partidos cargados {len(matches)} · filas {len(rows)} · "
          f"partidos evaluados {len({r[7] for r in rows})}")
    for title, key in (("mitades · por mercado (todas las ligas)", lambda r: r[2]),
                       ("mitades · por mercado y liga", lambda r: f"{r[2]}|{r[1]}")):
        for line in rw.report(title, rw.walk_forward(rows, key), rw.final_params(rows, key)):
            print(line)
    # 24-dic (2ª petición): corrección solo del tramo 0,6-0,7 (rampa 0,55-0,6 y 0,7-0,75), misma validación.
    for title, key in (("mitades · CORRECCIÓN DEL TRAMO 0,6-0,7 · por mercado", lambda r: r[2]),
                       ("mitades · CORRECCIÓN DEL TRAMO 0,6-0,7 · por mercado y liga", lambda r: f"{r[2]}|{r[1]}")):
        ev = rw.walk_forward(rows, key, fit=rw.band_fit, app=rw.band_apply)
        for line in rw.report(title, ev, rw.final_params(rows, key, fit=rw.band_fit), fmt=rw.fmt_band,
                              formula="p' = p − d en 0,60-0,70 (rampa a 0 en 0,55-0,60 y 0,70-0,75)",
                              first_bin=2):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
