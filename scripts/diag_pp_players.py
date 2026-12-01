"""
Diagnóstico pp-v1 Jugadores: por qué no aparece la sección en las fichas web.

Comprueba en solo lectura:
 1. ¿Existe match_preview_metrics/pp-v1_backtest? ¿Tiene LABEL_EDGE?
 2. ¿Cuántos docs en hl_match_players?
 3. ¿Cuántas fichas de las 8 ligas para los próximos 3 días tienen pp_players?
 4. ¿Cuántos (div, equipo) se mapean en hl_of para esos partidos?
 5. ¿Cuándo fue escrita (computed_at) cada ficha vs. commit 8b55f97 (2026-11-30)?
"""
from __future__ import annotations
import os, sys, json
ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "services", "sports-agent"))

from datetime import datetime, timezone, timedelta
from collections import Counter

SEP = "=" * 72
LEAGUES_8 = {"SP1", "SP2", "I1", "E0", "F1", "P1", "D1", "N1"}
COMMIT_DATE = datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc)
NOW = datetime.now(timezone.utc)
HORIZON = NOW + timedelta(days=3)

def main():
    from shared.firestore_client import col, iter_all
    from analyzers import player_preview as pp
    from analyzers.match_preview_store import _pp_load, _pp_team_to_hl, METRICS, PREVIEWS
    from analyzers.match_preview import LABEL_EDGE

    print(SEP)
    print("DIAGNÓSTICO pp-v1 Jugadores")
    print(SEP)

    # ── 1. Documento de métricas pp-v1 ──────────────────────────────────────
    print("\n1) match_preview_metrics/pp-v1_backtest")
    metrics_ref = col(METRICS).document(pp.METRICS_DOC).get()
    if not metrics_ref.exists:
        print("   NO EXISTE → _pp_load devuelve None inmediatamente.")
        print("   Causa: el backtest de pp-v1 no se ha guardado en Firestore.")
        metrics_ok = False
    else:
        md = metrics_ref.to_dict() or {}
        pp_labels = {mk: lab for mk, lab in (md.get("labels") or {}).items()}
        edge_mks = [mk for mk, lab in pp_labels.items() if lab == LABEL_EDGE]
        print(f"   Existe. {len(pp_labels)} mercados. LABEL_EDGE en: {edge_mks or '(ninguno)'}")
        metrics_ok = bool(edge_mks)
        if not metrics_ok:
            print("   CAUSA: ningún mercado tiene 'ventaja medida' → _pp_load devuelve None.")

    # ── 2. hl_match_players ──────────────────────────────────────────────────
    print("\n2) hl_match_players (historial de partidos de jugadores)")
    hl_docs = [d.to_dict() or {} for d in iter_all("hl_match_players")]
    n_games = len(hl_docs)
    print(f"   {n_games} docs en hl_match_players.")
    if n_games == 0:
        print("   CAUSA: sin datos de jugadores → _pp_load devuelve None.")
    else:
        divs_in_hl = Counter(d.get("div") for d in hl_docs)
        print(f"   Ligas con datos: {dict(divs_in_hl.most_common(10))}")
        dates = sorted(d.get("date", "") for d in hl_docs if d.get("date"))
        if dates:
            print(f"   Rango de fechas: {dates[0]} – {dates[-1]}")

    # ── 3. Fichas próximos 3 días en las 8 ligas ────────────────────────────
    print(f"\n3) Fichas match_previews para las 8 ligas · próximos 3 días")
    previews = [d.to_dict() or {} for d in iter_all(PREVIEWS)]
    upcoming = [p for p in previews
                if p.get("div") in LEAGUES_8
                and p.get("group") not in ("cups", "women", "basket", "uefa")
                and p.get("kickoff_utc")
                and NOW <= datetime.fromisoformat(p["kickoff_utc"].replace("Z", "+00:00")) <= HORIZON]
    print(f"   {len(upcoming)} fichas en las 8 ligas · próximos 3 días.")
    n_with_pp = sum(1 for p in upcoming if p.get("pp_players"))
    n_without  = len(upcoming) - n_with_pp
    print(f"   Con pp_players   : {n_with_pp}")
    print(f"   Sin pp_players   : {n_without}")

    if upcoming:
        # Cuándo fue escrita cada ficha
        pre  = [p for p in upcoming if _dt(p.get("computed_at")) and _dt(p.get("computed_at")) < COMMIT_DATE]
        post = [p for p in upcoming if _dt(p.get("computed_at")) and _dt(p.get("computed_at")) >= COMMIT_DATE]
        no_dt = [p for p in upcoming if not _dt(p.get("computed_at"))]
        print(f"   Escritas ANTES del 30-nov (commit 8b55f97): {len(pre)}")
        print(f"   Escritas DESPUÉS del 30-nov              : {len(post)}")
        print(f"   Sin computed_at                          : {len(no_dt)}")
        if pre:
            print("   → Fichas antiguas no se reescriben si el hash no cambia.")
        if post and n_with_pp == 0:
            print("   → Escritas después del 30-nov pero SIN pp_players: _pp_load falla.")

    # ── 4. Mapeo (div, equipo) → hl_id ──────────────────────────────────────
    print(f"\n4) Mapeo (div, equipo) → hl_id (_pp_team_to_hl)")
    if n_games > 0 and upcoming:
        games = pp.games_from_docs(hl_docs)
        fx_mini = [{"div": p["div"], "home_team": p["home_team"], "away_team": p["away_team"]}
                   for p in upcoming]
        hl_of = _pp_team_to_hl(games, fx_mini)
        total_teams = sum(2 for _ in upcoming)
        mapped = sum(2 for p in upcoming
                     if hl_of.get((p["div"], p["home_team"])) and hl_of.get((p["div"], p["away_team"])))
        unmapped = [(p["div"], p["home_team"], p["away_team"]) for p in upcoming
                    if not hl_of.get((p["div"], p["home_team"])) or not hl_of.get((p["div"], p["away_team"]))]
        print(f"   {mapped}/{total_teams} equipos mapeados.")
        if unmapped:
            print(f"   Sin mapear ({len(unmapped)} partidos):")
            for div, h, a in unmapped[:10]:
                hm = hl_of.get((div, h))
                am = hl_of.get((div, a))
                print(f"     {div}  {h} vs {a}  → home_id={hm}  away_id={am}")
        else:
            print("   Todos los equipos mapeados correctamente.")
    else:
        print("   Sin datos para verificar (hl_match_players vacío o sin fichas próximas).")

    # ── 5. Resumen ───────────────────────────────────────────────────────────
    print(f"\n{SEP}")
    print("RESUMEN DE CAUSAS:")
    if not metrics_ok:
        print("  A) match_preview_metrics/pp-v1_backtest ausente o sin LABEL_EDGE.")
    if n_games == 0:
        print("  B) hl_match_players vacío.")
    if n_with_pp == 0 and n_without > 0 and metrics_ok and n_games > 0:
        pre_pct = len(pre) / max(len(upcoming), 1) * 100 if 'pre' in dir() else 0
        print(f"  C) Fichas en Firestore sin pp_players:")
        if 'pre' in dir() and pre:
            print(f"     {len(pre)} fichas escritas antes del 30-nov → hash 'igual' → decide() no las reescribe.")
        if 'post' in dir() and post:
            print(f"     {len(post)} fichas post-30-nov pero sin pp_players → _pp_load falla en la pasada.")
    print(SEP)


def _dt(val):
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


if __name__ == "__main__":
    main()
