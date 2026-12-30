"""
services/sports-agent/analyzers/trend_grader.py

Gradúa las señales de trend_signals (feed de tendencias, sin cuotas) en su
PROPIA colección trend_accuracy_log — nunca toca accuracy_log/predictions/
shadow_trades ni pesos del modelo.

Dos rutas de graduación (una por FUENTE de verificación, comparten pattern_type
series+model porque ambas se resuelven contra el marcador final):

  series + model — contra el marcador real: col('match_results'), ya escrito
            por update_finished_matches (goals_home/goals_away por match_id).
            "series" = hit-rate histórico del propio equipo; "model" = salida
            de Poisson/ELO (doble oportunidad, DNB, total exacto, margen) —
            evidencia de otra naturaleza, pero se resuelve igual: contra el
            resultado final.
  rolling — contra el CSV de football-data.co.uk (HC/AC/HY/AR/HS/AS/HST/AST/
            HF/AF/HTHG/HTAG), buscando la fila del partido concreto por
            equipos+fecha. Mismo CSV gratis que ya descarga fdco_collector —
            sin llamada ni coste nuevo.

result puede ser "hit"/"miss"/"void" — "void" solo lo usa DNB cuando el
partido acaba en empate (en un Draw No Bet real se anula el envite, no es un
fallo del patrón). El dashboard excluye "void" del hit-rate.
"""
import logging
from datetime import date, datetime, timezone

from google.cloud.firestore_v1.base_query import FieldFilter

from analyzers.match_preview_docs_cache import STAMP, stamp_now
from shared.report_docs_cache import stamp
from collectors.fdco_collector import FDCO_LEAGUES, _slugify, fetch_league_csv

logger = logging.getLogger(__name__)

# No perseguir partidos demasiado viejos si el resultado/CSV nunca llega
# (equipo desciende de categoría, liga deja de tener stats, etc.) — se
# abandonan para no acumular pendientes para siempre.
_GRADE_MAX_AGE_DAYS = 21

_LOG = "trend_accuracy_log"


def _parse_iso_date(raw) -> date | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw)[:10]).date()
    except ValueError:
        return None


def _names_match(a: str, b: str) -> bool:
    na, nb = _slugify(a or ""), _slugify(b or "")
    return bool(na and nb) and (na == nb or na in nb or nb in na)


# ── Series + model: contra match_results ────────────────────────────────────────

def _grade_series_doc(sig: dict, result: dict) -> str | None:
    gh, ga = result.get("goals_home"), result.get("goals_away")
    if gh is None or ga is None:
        return None
    market = sig.get("market")
    threshold = sig.get("threshold")

    if market in ("team_goals_over", "team_goals_over_3", "btts", "handicap"):
        gf, ga_team = (gh, ga) if sig.get("side") == "home" else (ga, gh)
        if market in ("team_goals_over", "team_goals_over_3"):
            return "hit" if gf >= threshold else "miss"
        if market == "btts":
            return "hit" if (gf > 0 and ga_team > 0) else "miss"
        if market == "handicap":
            return "hit" if (gf - ga_team) >= threshold else "miss"
        return None

    if market == "double_chance":
        sel = sig.get("selection") or ""
        winner = "1" if gh > ga else ("2" if gh < ga else "X")
        return "hit" if winner in sel else "miss"

    if market == "dnb":
        if gh == ga:
            return "void"  # empate → se anula, no es un fallo del patrón
        winner_side = "home" if gh > ga else "away"
        return "hit" if winner_side == sig.get("side") else "miss"

    if market == "exact_total":
        return "hit" if (gh + ga) == threshold else "miss"

    if market == "win_margin":
        return "hit" if (gh - ga) == threshold else "miss"

    return None


async def grade_series_signals() -> dict:
    from shared.firestore_client import col

    pending = [(k, v) for k, v in pending_signals().items() if v.get("pattern_type") in ("series", "model")]
    graded, skipped = 0, 0
    today = datetime.now(timezone.utc).date()

    for doc_id, sig in pending:
        match_id = sig.get("match_id", "")
        if not match_id:
            continue
        try:
            snap = col("match_results").document(match_id).get()
        except Exception:
            logger.error("trend_grader: error leyendo match_results %s", match_id, exc_info=True)
            continue

        if not snap.exists:
            match_date = _parse_iso_date(sig.get("match_date"))
            if match_date and (today - match_date).days > _GRADE_MAX_AGE_DAYS:
                skipped += 1
                _expire(doc_id, "sin_resultado")
            continue

        result = _grade_series_doc(sig, snap.to_dict() or {})
        if result is None:
            continue
        _write_grade(doc_id, sig, result, "match_results")
        graded += 1

    logger.info("trend_grader(series+model): %d graduadas, %d abandonadas por antigüedad", graded, skipped)
    return {"graded": graded, "skipped": skipped}


# ── Rolling: córners/tarjetas/expulsiones contra el CSV football-data.co.uk ────

def _season_year_for_date(d: date) -> int:
    """football-data.co.uk codifica temporada por año de FIN (2024/25 → 2025)."""
    return d.year + 1 if d.month >= 7 else d.year


def _find_fdco_row(rows: list[dict], home_team: str, away_team: str, target: date) -> dict | None:
    for row in rows:
        row_date = None
        raw_date = (row.get("Date") or "").strip()
        for fmt in ("%d/%m/%Y", "%d/%m/%y"):
            try:
                row_date = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                continue
        if not row_date or abs((row_date - target).days) > 1:
            continue
        if _names_match(row.get("HomeTeam", ""), home_team) and _names_match(row.get("AwayTeam", ""), away_team):
            return row
    return None


async def grade_rolling_signals() -> dict:
    from shared.firestore_client import col

    pending = [(k, v) for k, v in pending_signals().items() if v.get("pattern_type") == "rolling"]
    if not pending:
        return {"graded": 0, "skipped": 0}

    today = datetime.now(timezone.utc).date()
    # Cachear el CSV por (liga, season_year) dentro de esta pasada — varias
    # señales de la misma jornada comparten la misma descarga.
    csv_cache: dict[tuple[str, int], list[dict]] = {}
    graded, skipped = 0, 0

    for doc_id, sig in pending:
        league = sig.get("league", "")
        match_date = _parse_iso_date(sig.get("match_date"))
        if league not in FDCO_LEAGUES:
            # Nunca se podrá graduar (sin CSV): fuera de las pendientes cuando pase el plazo.
            if match_date and (today - match_date).days > _GRADE_MAX_AGE_DAYS:
                skipped += 1
                _expire(doc_id, "liga_sin_csv")
            continue
        if not match_date or match_date >= today:
            continue  # sin fecha válida o el partido aún no se ha jugado
        if (today - match_date).days > _GRADE_MAX_AGE_DAYS:
            skipped += 1
            _expire(doc_id, "sin_fila_csv")
            continue

        cache_key = (league, _season_year_for_date(match_date))
        if cache_key not in csv_cache:
            csv_cache[cache_key] = await fetch_league_csv(cache_key[0], cache_key[1])
        rows = csv_cache[cache_key]
        if not rows:
            continue

        row = _find_fdco_row(rows, sig.get("home_team", ""), sig.get("away_team", ""), match_date)
        if not row:
            continue

        is_home = sig.get("side") == "home"
        market = sig.get("market")
        threshold = sig.get("threshold")
        try:
            if market == "corners":
                actual = float(row.get("HC") or 0) if is_home else float(row.get("AC") or 0)
                threshold = threshold or 0
            elif market == "cards":
                actual = float(row.get("HY") or 0) if is_home else float(row.get("AY") or 0)
                threshold = threshold or 0
            elif market == "red_cards":
                # "Expulsión probable" no guarda umbral (la media de rojas/partido
                # es casi siempre <1) — se gradúa como "¿hubo al menos 1 roja?".
                actual = float(row.get("HR") or 0) if is_home else float(row.get("AR") or 0)
                threshold = 1
            elif market == "shots":
                actual = float(row.get("HS") or 0) if is_home else float(row.get("AS") or 0)
                threshold = threshold or 0
            elif market == "shots_on_target":
                actual = float(row.get("HST") or 0) if is_home else float(row.get("AST") or 0)
                threshold = threshold or 0
            elif market == "fouls":
                actual = float(row.get("HF") or 0) if is_home else float(row.get("AF") or 0)
                threshold = threshold or 0
            elif market == "ht_goals":
                # "Gol en la 1ª parte probable" — mismo caso que expulsiones,
                # sin umbral guardado: "¿marcó 1+ en la 1ª parte?".
                actual = float(row.get("HTHG") or 0) if is_home else float(row.get("HTAG") or 0)
                threshold = 1
            else:
                continue
        except ValueError:
            continue

        result = "hit" if actual >= threshold else "miss"
        _write_grade(doc_id, sig, result, "fdco_csv", extra={"actual": actual})
        graded += 1

    logger.info("trend_grader(rolling): %d graduadas, %d abandonadas por antigüedad", graded, skipped)
    return {"graded": graded, "skipped": skipped}


GRADED_EXPIRED = "caducada"


def pending_signals() -> dict[str, dict]:
    """{id: doc} de trend_signals con graded == False, por la copia incremental (shared/report_docs_cache,
    copia «trend_pending»; 30-dic, cuota gratis de Firestore: antes ~1.700 documentos leídos enteros en
    cada lectura, dos o tres veces por pasada de trend-grade, ~3.400 al día). Toda escritura en
    trend_signals pone touched_at (trend_finder y este módulo); la copia se rehace sola si el recuento no
    cuadra y cada 28 días. Si la copia falla, lectura completa como antes."""
    from shared.firestore_client import col
    from shared.report_docs_cache import load, snaps_by_id

    def full() -> dict:
        return snaps_by_id(col("trend_signals").where(filter=FieldFilter("graded", "==", False)).stream())
    return load("trend_pending", "trend_signals", ("graded", "==", False), full=full)


def _expire(doc_id: str, reason: str) -> None:
    """Señal que ya no se puede graduar (más de _GRADE_MAX_AGE_DAYS sin resultado): sale de las
    pendientes (graded == False) para no releerla en cada pasada (28-dic, cuota gratis de Firestore:
    ~3.100 lecturas al día, casi todas de señales abandonadas). No va a trend_accuracy_log: no cuenta
    como acierto ni como fallo, igual que antes."""
    from shared.firestore_client import col

    try:
        col("trend_signals").document(doc_id).update({
            "graded": GRADED_EXPIRED, "expired_at": datetime.now(timezone.utc).isoformat(),
            "expired_reason": reason, **stamp(),
        })
    except Exception:
        logger.error("trend_grader: error marcando caducada %s", doc_id, exc_info=True)


def _write_grade(doc_id: str, sig: dict, result: str, source: str, extra: dict | None = None) -> None:
    from shared.firestore_client import col

    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        col("trend_signals").document(doc_id).update({
            "graded": True, "result": result, "graded_at": now_iso, "grade_source": source, **stamp(),
        })
    except Exception:
        logger.error("trend_grader: error actualizando trend_signals %s", doc_id, exc_info=True)
        return

    log_doc = {
        "signal_id": doc_id, "pattern_type": sig.get("pattern_type"), "market": sig.get("market"),
        # Señales anteriores a rule_id: todas salieron de la regla original (v1).
        "rule_id": sig.get("rule_id") or f"{sig.get('market')}.v1",
        "shadow": bool(sig.get("shadow")),  # variante en sombra: fuera del acierto y la calibración
        "team": sig.get("team"), "league": sig.get("league"), "match_id": sig.get("match_id"),
        "sample_size": sig.get("sample_size"), "rate_or_ratio": sig.get("rate_or_ratio"),
        "model_prob": sig.get("model_prob"),
        # Puntuación del partido al enviarse (informativo: acierto por tramo en los resúmenes).
        "fixture_total_score": sig.get("fixture_total_score"),
        # Cuándo se generó (variantes en sombra: el recuento cuenta desde TREND_VARIANT_COUNT_SINCE).
        "generated_at": sig.get("generated_at"),
        "result": result, "graded_at": now_iso, "grade_source": source,
        **(extra or {}),
        # Sello de carga: la copia incremental de _read_accuracy_log lee solo lo escrito desde la
        # pasada anterior (17-dic, cuota gratis de Firestore).
        STAMP: stamp_now(),
    }
    try:
        col("trend_accuracy_log").document(doc_id).set(log_doc)
    except Exception:
        logger.error("trend_grader: error guardando trend_accuracy_log %s", doc_id, exc_info=True)


# Campos de trend_accuracy_log que leen la calibración, las promociones y los resúmenes diario y semanal
# (trend_calibration, trend_variants, trend_daily, trend_weekly). Si alguno empieza a usar otro campo,
# añadirlo aquí: cambia la clave de la copia y la siguiente pasada recarga entera.
LOG_FIELDS = ("signal_id", "pattern_type", "market", "rule_id", "shadow", "duplicate_of", "rate_or_ratio",
              "fixture_total_score", "generated_at", "graded_at", "result")


def _project_log(d: dict) -> dict:
    """Fila de trend_accuracy_log reducida a LOG_FIELDS (los que falten siguen sin estar). Las fechas que
    no sean texto pasan a texto con str(), como las lee quien las usa (str(r.get("generated_at"))…): así
    la fila es la misma venga de la lectura completa o de la copia."""
    return {k: (d[k] if d[k] is None or isinstance(d[k], (str, int, float, bool, list, dict)) else str(d[k]))
            for k in LOG_FIELDS if k in d}


def accuracy_log_source():
    from analyzers import match_preview_docs_cache as dc
    return dc.Source(_LOG, _LOG, [], _project_log, tag=",".join(LOG_FIELDS))


def _read_accuracy_log() -> list[dict] | None:
    """trend_accuracy_log entero, por la copia incremental de match_preview_docs_cache (17-dic, cuota
    gratis de Firestore: antes ~6.000 documentos en cada pasada y creciendo; ahora la copia + solo las
    graduaciones escritas desde la pasada anterior, que llevan loaded_at, + un recuento). Recarga completa
    si el recuento no cuadra y cada 7-11 días (cubre arreglos a mano sin loaded_at). Orden por id de
    documento, como la lectura de antes."""
    from analyzers import match_preview_docs_cache as dc
    try:
        docs, _ = dc.load(accuracy_log_source(), datetime.now(timezone.utc), save=True)
        return [docs.pop(k) for k in sorted(docs)]
    except Exception:
        logger.error("trend_grader: error leyendo trend_accuracy_log (cada paso lo leerá por su cuenta)",
                     exc_info=True)
        return None


async def run_trend_grader() -> dict:
    """Punto de entrada del job periódico (/run-trend-grade)."""
    series_result = await grade_series_signals()
    rolling_result = await grade_rolling_signals()

    # trend_accuracy_log se lee UNA vez, ya con las graduaciones de arriba, y se pasa a la
    # calibración, las promociones y los resúmenes (13-dic, cuota gratis de Firestore: antes
    # lo leía entero cada uno, 3-4 veces por pasada). Si falla, cada uno lo lee como antes.
    log_rows = _read_accuracy_log()

    # Auto-calibración por mercado (analyzers/trend_calibration.py) — recalcula
    # con el trend_accuracy_log ya actualizado por las dos graduaciones de
    # arriba. Aislada: un fallo aquí no debe tirar la graduación en sí.
    try:
        from analyzers.trend_calibration import run_trend_calibration
        calibration_result = await run_trend_calibration(log_rows=log_rows)
    except Exception:
        logger.error("trend_grader: error en auto-calibración", exc_info=True)
        calibration_result = {"markets_updated": 0, "error": "unhandled"}

    # Promoción de variantes en sombra (analyzers/trend_variants.py): marca las LISTAS y
    # solo promueve las confirmadas. Antes del resumen para que este vea el estado nuevo.
    try:
        from analyzers.trend_variants import evaluate_promotions
        promotion_result = await evaluate_promotions(log_rows=log_rows)
    except Exception:
        logger.error("trend_grader: error evaluando promociones", exc_info=True)
        promotion_result = {"error": "unhandled"}

    # Resumen semanal al tema "Tendencias" (solo lunes, marca por semana) — tras
    # graduar y calibrar para que incluya el fin de semana. Aislado igual.
    try:
        from analyzers.trend_weekly import run_trend_weekly_summary
        weekly_result = await run_trend_weekly_summary(log_rows=log_rows)
    except Exception:
        logger.error("trend_grader: error en resumen semanal", exc_info=True)
        weekly_result = {"sent": False, "reason": "unhandled"}

    # Resumen diario al mismo tema (todos los días menos el lunes, que sale el semanal;
    # marca por día). Aislado igual.
    try:
        from analyzers.trend_daily import run_trend_daily_summary
        daily_result = await run_trend_daily_summary(log_rows=log_rows)
    except Exception:
        logger.error("trend_grader: error en resumen diario", exc_info=True)
        daily_result = {"sent": False, "reason": "unhandled"}

    logger.info(
        "trend_grader: series+model=%s rolling=%s calibration=%s promotion=%s weekly=%s daily=%s",
        series_result, rolling_result, calibration_result, promotion_result, weekly_result,
        daily_result,
    )
    return {"series": series_result, "rolling": rolling_result, "calibration": calibration_result,
            "promotion": promotion_result, "weekly": weekly_result, "daily": daily_result}
