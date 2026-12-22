"""Exenciones de índice de un solo campo en Firestore (11-dic, dejar el tamaño por debajo de 1 GiB).

Firestore indexa por defecto cada campo (ascendente, descendente y, en listas, array-contains). En
este proyecto los índices ocupan ~80 % de lo guardado (desglose firestore-usage del 11-dic: 1,33 GiB
de índices frente a 0,30 de datos). Este script quita el índice SOLO de los campos de EXEMPT, que
ninguna consulta del código usa para filtrar ni ordenar (comprobado con grep de FieldFilter, where y
order_by en services/, shared/ y scripts/ el 11-dic; los campos consultados están en QUERIED y el
script se niega a tocarlos). No borra ni cambia datos; se deshace quitando la exención.

Por defecto SOLO LECTURA: lista el estado de cada campo. Con CONFIRMAR=APLICAR pide a Firestore
quitar los índices de los campos que aún los tengan (una operación por campo, de una en una, y espera
a que termine cada una hasta TIME_BUDGET_MIN; lo que no dé tiempo queda para la siguiente pasada).
Log: nombre de colección (sin prefijo), campo, estado y números.
Entorno: TOKEN (gcloud auth print-access-token), PROJECT, FIRESTORE_COLLECTION_PREFIX, CONFIRMAR,
TIME_BUDGET_MIN (30).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("TOKEN", "")
PROJECT = os.environ.get("PROJECT", "prediction-intelligence")
PREFIX = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
BASE = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)"

# Campos que alguna consulta usa (where / FieldFilter / order_by en el código, 11-dic): nunca se tocan.
QUERIED = {
    "type", "match_date", "timestamp", "kickoff_utc", "result", "status", "market_id", "created_at", "sport",
    "league", "group", "alerted", "graded", "analyzed_at", "match_id", "edge", "source", "competition",
    "season", "home_team_id", "fixture_id", "team_id", "sent_at", "home_team", "enriched_at", "blocked_at",
    "week", "pattern_type", "away_team_id", "volume_24h", "team_name", "symbol", "signal_id", "expires_at",
    "div", "updated_at", "recorded_at", "name", "market_b", "market_a", "market", "league_id", "generated_at",
    "cutoff", "claimed_at", "category", "unified_score", "hl_season", "correct", "closed_at",
    "loaded_at",  # 17-dic: carga incremental de match_preview_docs_cache (where loaded_at >= corte)
    "touched_at",  # 22-dic: carga incremental del informe diario (shared/report_docs_cache)
}

_PREVIEW_FIELDS = ["stats", "teams", "params", "odds", "pp_players", "np_players", "player_pill", "np_pill"]
EXEMPT = {
    "enriched_matches": [
        "away_team", "poisson_home_win", "poisson_draw", "poisson_away_win", "home_xg", "away_xg", "poisson_fit",
        "elo_home_win_prob", "home_elo", "away_elo", "home_avg_corners_for", "home_avg_corners_against",
        "away_avg_corners_for", "away_avg_corners_against", "home_form_score", "away_form_score",
        "home_home_split", "home_away_split", "away_home_split", "away_away_split", "h2h_advantage",
        "h2h_sufficient", "home_streak", "away_streak", "home_days_rest", "away_days_rest", "odds_opening",
        "odds_current", "odds_movement", "data_quality", "schema_version"],
    "hl_match_players": ["teams", "unreliable_fields_dropped", "fields_version"],
    "hl_uefa_match_players": ["teams", "unreliable_fields_dropped", "fields_version"],
    "hl_team_stats": ["stats"],
    "match_previews": _PREVIEW_FIELDS,
    "match_previews_women": _PREVIEW_FIELDS,
    "match_previews_uefa": _PREVIEW_FIELDS,
    "match_previews_basket": _PREVIEW_FIELDS,
    "match_previews_cups": _PREVIEW_FIELDS,
    "fdco_team_market_rates": ["markets"],
    "nba_games": ["home", "away"],
    "eur_games": ["home", "away"],
    # 18-dic: almacén de ligas extra (collectors/extra_league_csv.py); se lee por id de doc.
    "extra_league_csv": ["csv", "encoding", "n", "hash"],
    "fdco_team_matches": [
        "cards_against", "cards_for", "cards_total", "cards_convention", "corners_against", "corners_for",
        "corners_total", "fouls_against", "fouls_for", "fouls_total", "fouls_note", "goals_against", "goals_for",
        "ht_goals_against", "ht_goals_for", "reds_against", "reds_for", "saves_derived", "saves_source",
        "shots_against", "shots_for", "shots_total", "sot_against", "sot_for", "sot_total", "xg_against",
        "xg_for", "yellows_against", "yellows_for", "match_key", "opponent", "own_goal_probable", "side",
        "team_slug"],
}


def check_lists() -> None:
    """Ningún campo de EXEMPT puede estar en QUERIED (ni como prefijo de un campo consultado)."""
    for coll, fields in EXEMPT.items():
        for f in fields:
            bad = [q for q in QUERIED if q == f or q.startswith(f + ".")]
            if bad:
                raise SystemExit(f"{coll}.{f} se consulta ({bad}): no se exime")


def _req(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": {"code": e.code}}
    except Exception as e:
        return {"error": {"code": type(e).__name__}}


def field_url(coll: str, field: str) -> str:
    return f"{BASE}/collectionGroups/{PREFIX}{coll}/fields/{field}"


def state(coll: str, field: str) -> str:
    """'exento' (sin índices propios ni heredados), 'indexado' (los de por defecto o alguno) o 'error N'.
    Un campo sin configuración propia devuelve los índices heredados (usesAncestorConfig)."""
    d = _req("GET", field_url(coll, field))
    if "error" in d:
        return "indexado" if d["error"]["code"] == 404 else f"error {d['error']['code']}"
    cfg = d.get("indexConfig") or {}
    return "exento" if not cfg.get("indexes") and not cfg.get("usesAncestorConfig") else "indexado"


def exempt(coll: str, field: str, deadline: float) -> str:
    op = _req("PATCH", field_url(coll, field) + "?updateMask=indexConfig", {"indexConfig": {"indexes": []}})
    if "error" in op:
        return f"error {op['error']['code']}"
    name = op.get("name")
    while name and not op.get("done"):
        if time.monotonic() > deadline:
            return "en curso (sigue en Firestore)"
        time.sleep(10)
        nxt = _req("GET", f"https://firestore.googleapis.com/v1/{name}")
        if "error" in nxt and "name" not in nxt:
            return f"error al consultar la operación {nxt['error'].get('code')}"
        op = nxt
    if op.get("error"):
        return f"falló ({op['error'].get('code')})"
    return "exento"


def main() -> int:
    check_lists()
    apply = os.environ.get("CONFIRMAR") == "APLICAR"
    deadline = time.monotonic() + float(os.environ.get("TIME_BUDGET_MIN", "30")) * 60
    counts: dict = {}
    print(f"{'colección':26} {'campo':28} estado")
    for coll, fields in EXEMPT.items():
        for f in fields:
            st = state(coll, f)
            if apply and st == "indexado":
                st = "→ " + exempt(coll, f, deadline)
            counts[st] = counts.get(st, 0) + 1
            print(f"{coll:26} {f:28} {st}")
    print(f"\nCampos: {sum(len(v) for v in EXEMPT.values())} · {counts}")
    print("Aplicado." if apply else "Solo lectura (CONFIRMAR=APLICAR para quitar los índices).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
