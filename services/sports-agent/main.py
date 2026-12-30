"""
sports-agent — FastAPI service
Endpoints: /run-collect /run-enrich /run-analyze /run-learning /run-backtest /clear-odds-cache /health /status
Todos los endpoints /run-* devuelven 202 Accepted inmediatamente.
El trabajo real se ejecuta en background (asyncio.create_task).
Cloud Run timeout=1800s para /run-collect (puede tardar hasta 15min con rate limit football-data.org).
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from google.cloud.firestore_v1.base_query import FieldFilter

load_dotenv()

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
# httpx/httpcore loguean a INFO la URL completa de cada request, y varias APIs
# (odds-api.io, The Odds API) llevan la apiKey en el query string → la clave acababa
# en claro en Cloud Logging. WARNING los silencia salvo errores reales.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Aplica el parche de compatibilidad grpc/firestore al arrancar (ver shared/firestore_client.py).
# Los usos de col() aquí son perezosos; esto garantiza que el parche esté puesto antes.
# Tras logging.basicConfig para que su INFO de confirmación sea visible.
import shared.firestore_client  # noqa: F401,E402

app = FastAPI(title="sports-agent")


# Lecturas de Firestore por trabajo (12-dic, cuota gratis): el mismo contador que job_runner usa en
# el runner. Se instala al arrancar uvicorn (job_runner no dispara el startup: instala el suyo).
# Solo cuenta; nunca para el servicio.
_ACTIVE_JOBS: list[str] = []


@app.on_event("startup")
async def _install_read_counter() -> None:
    try:
        import job_runner
        job_runner.install_read_counter()
    except Exception as exc:
        logger.warning("contador de lecturas no disponible (%s)", type(exc).__name__)


def _reads_line(job_name: str, before: dict, others: set) -> str:
    """Documentos leídos durante el trabajo, por colección (solo nombres y números). Si otro
    trabajo corrió a la vez en esta instancia, sus lecturas van incluidas y se dice cuáles."""
    from collections import Counter
    import job_runner
    delta = Counter(job_runner.READS)
    delta.subtract(before)
    delta = Counter({k: v for k, v in delta.items() if v > 0})
    top = ", ".join(f"{k}={v}" for k, v in delta.most_common(25))
    line = (f"lecturas Firestore {job_name}: {sum(delta.values())} documentos; por colección: "
            f"{top or 'ninguna'}")
    if others:
        line += "; a la vez en la instancia: " + ", ".join(sorted(others))
    return line

CLOUD_RUN_TOKEN = os.environ.get("CLOUD_RUN_TOKEN", "")

# Tope de re-siembras de temporada anterior por ciclo de collect (ver _collect_football).
# Cada una cuesta una llamada extra a football-data.org = 6,5s de rate-limit. El collect
# completo ya ronda los 27 min contra un timeout de Cloud Run de 30 min, así que el
# backfill se reparte entre ciclos en vez de hacerse de golpe.
_SEASON_BACKFILL_MAX_PER_RUN = int(os.environ.get("SEASON_BACKFILL_MAX_PER_RUN", "10"))

# Límites de la limpieza de upcoming_matches (ver _cleanup_stale_upcoming).
_STALE_CLEANUP_MAX_DELETES = int(os.environ.get("STALE_CLEANUP_MAX_DELETES", "12000"))
_FIRESTORE_BATCH_SIZE = 500   # tope duro de operaciones por batch en Firestore

# Centinela alto para consultas por prefijo en Firestore: match_id >= base AND
# match_id < base + _PREFIX_HI captura "base", "base_btts", "base_ou25_oaio"…
_PREFIX_HI = ""

# Timestamps de ultima ejecucion (en memoria — se pierden al reiniciar)
_status: dict = {"last_collect": None, "last_enrich": None, "last_analyze": None}

# Estado del backtest de calidad (backtest_engine) — persiste en memoria
_backtest_status: dict = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "result": None,   # dict con métricas al completar
    "error": None,
}


def verify_token(x_cloud_token: str = Header(...)) -> None:
    """Valida el token secreto para proteger los endpoints /run-*."""
    if x_cloud_token != CLOUD_RUN_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/status")
async def status() -> dict:
    return {
        "last_collect": _status["last_collect"],
        "last_enrich": _status["last_enrich"],
        "last_analyze": _status["last_analyze"],
    }


@app.get("/api/quota")
async def api_quota() -> dict:
    """Estado de cuotas de todas las APIs externas (diarias y mensuales)."""
    from shared.api_quota_manager import quota
    return {
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "daily": quota.get_quota_status(),
        "monthly": quota.get_monthly_status(),
        "odds_sources_exhausted": quota.all_monthly_exhausted(["the_odds_api", "oddspapi"]),
    }


@app.post("/admin/reset-quota/{api_name}", dependencies=[Depends(verify_token)])
async def admin_reset_quota(api_name: str) -> dict:
    """
    Resetea remaining_reported de una API mensual en Firestore.
    Útil cuando la cuota se renueva pero el flag persiste del mes anterior.
    """
    from shared.api_quota_manager import quota, _this_month
    month = _this_month()
    key = f"{api_name}_monthly_{month}"
    try:
        quota._col().document(key).set({"remaining_reported": None}, merge=True)
        logger.info("admin_reset_quota: %s reseteado para %s", api_name, month)
        return {"ok": True, "api": api_name, "key": key, "month": month}
    except Exception as e:
        logger.error("admin_reset_quota: error reseteando %s — %s", api_name, e)
        raise HTTPException(status_code=500, detail=str(e))


async def _stream_job(coro_func, job_name: str):
    """
    Ejecuta coro_func() manteniendo la conexion HTTP abierta hasta completion.
    Emite 'ping Xs' cada 30s para que Cloud Run no mate el proceso (min-instances=0).
    El caller recibe 200 con stream de texto; la ultima linea es 'done Xs' o 'error: ...'.
    """
    try:
        import job_runner
        before, others = dict(job_runner.READS), set(_ACTIVE_JOBS)
    except Exception:
        before, others = None, set()
    _ACTIVE_JOBS.append(job_name)
    task = asyncio.create_task(coro_func())
    start = datetime.now(timezone.utc)
    yield f"started: {job_name}\n"

    try:
        while not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=30.0)
            except asyncio.TimeoutError:
                elapsed = (datetime.now(timezone.utc) - start).total_seconds()
                yield f"ping {elapsed:.0f}s\n"
                others.update(_ACTIVE_JOBS)
            except Exception as exc:
                yield f"error: {exc}\n"
                return
    finally:
        others.update(_ACTIVE_JOBS)
        _ACTIVE_JOBS.remove(job_name)
        others.discard(job_name)
    if before is not None:
        try:
            line = _reads_line(job_name, before, others)
            logger.info(line)
            yield line + "\n"
        except Exception as exc:
            logger.warning("contador de lecturas: %s", type(exc).__name__)

    elapsed = (datetime.now(timezone.utc) - start).total_seconds()
    exc = task.exception()
    if exc:
        yield f"error: {exc}\n"
    else:
        yield f"done {elapsed:.0f}s\n"


@app.post("/run-collect", dependencies=[Depends(verify_token)])
async def run_collect() -> StreamingResponse:
    """Sincrono: mantiene conexion hasta completion (~10min con rate limit). Pings cada 30s."""
    return StreamingResponse(_stream_job(_bg_collect, "collect"), media_type="text/plain")


@app.post("/run-enrich", dependencies=[Depends(verify_token)])
async def run_enrich() -> StreamingResponse:
    """Sincrono: mantiene conexion hasta completion. Pings cada 30s."""
    return StreamingResponse(_stream_job(_bg_enrich, "enrich"), media_type="text/plain")


@app.get("/api/fixtures-sample", dependencies=[Depends(verify_token)])
async def fixtures_sample(date: str = "", n: int = 2) -> dict:
    """Debug: devuelve los primeros N fixtures de OddsPapi v4 para inspeccionar estructura."""
    from analyzers.corners_bookings import _fetch_fixtures_for_date
    from datetime import date as _date, timedelta
    target = _date.fromisoformat(date) if date else _date.today()
    week_end = target + timedelta(days=7)
    fixtures = await _fetch_fixtures_for_date(target, to_date=week_end)
    return {"total": len(fixtures), "sample": fixtures[:n]}


@app.post("/run-analyze", dependencies=[Depends(verify_token)])
async def run_analyze() -> StreamingResponse:
    """Sincrono: mantiene conexion hasta completion. Pings cada 30s."""
    return StreamingResponse(_stream_job(_bg_analyze, "analyze"), media_type="text/plain")


@app.post("/run-learning", dependencies=[Depends(verify_token)])
async def run_learning() -> StreamingResponse:
    """Sincrono: mantiene conexion hasta completion. Pings cada 30s."""
    return StreamingResponse(_stream_job(_bg_learning, "learning"), media_type="text/plain")


@app.post("/run-backtest", dependencies=[Depends(verify_token)])
async def run_backtest() -> JSONResponse:
    """202 inmediato → background: backtest histórico de calidad (backtest_engine).
    Puede tardar 30-60 min. Consultar progreso en GET /backtest/status."""
    if _backtest_status["running"]:
        return JSONResponse(
            status_code=409,
            content={"status": "already_running", "started_at": _backtest_status["started_at"]},
        )
    asyncio.create_task(_bg_sports_backtest())
    return JSONResponse(status_code=202, content={"status": "accepted", "job": "sports-backtest"})


@app.get("/backtest/status")
async def backtest_status() -> JSONResponse:
    """Estado actual del backtest de calidad (sin auth — solo lectura)."""
    return JSONResponse(content={
        "running": _backtest_status["running"],
        "started_at": _backtest_status["started_at"],
        "finished_at": _backtest_status["finished_at"],
        "result": _backtest_status["result"],
        "error": _backtest_status["error"],
    })


@app.post("/run-production-backtest", dependencies=[Depends(verify_token)])
async def run_production_backtest() -> JSONResponse:
    """
    202 → background: backtest sobre predictions resueltas de producción.
    Calcula accuracy por liga/mercado/edge/confianza y actualiza model_weights/current.
    Llamado automáticamente los lunes desde weekly-report.yml, después del reporte.
    """
    asyncio.create_task(_bg_production_backtest())
    return JSONResponse(status_code=202, content={"status": "accepted", "job": "production-backtest"})


async def _bg_production_backtest() -> None:
    try:
        from learner.backtest_engine import run_production_backtest as _run
        result = await _run()
        logger.info("production-backtest: completado — %s", result)
    except Exception as e:
        logger.error("production-backtest: error — %s", e, exc_info=True)


@app.post("/run-arb", dependencies=[Depends(verify_token)])
async def run_arb() -> JSONResponse:
    """APAGADO (13-dic): detector roto (back-back mal etiquetado) y sin datos: buscaba en
    enriched_matches por status, campo que esos documentos no tienen. Usar /run-matched-scan."""
    return JSONResponse(status_code=410, content={"status": "gone", "use": "/run-matched-scan"})


@app.post("/run-matched-scan", dependencies=[Depends(verify_token)])
async def run_matched_scan_endpoint() -> StreamingResponse:
    """
    Escáner matched-betting / surebets (motor back/lay real).
    Síncrono con pings cada 30s; la última línea trae el resumen JSON.
    Reemplaza a /run-arb (que usaba el detector roto).
    """
    return StreamingResponse(_stream_job(_bg_matched_scan, "matched-scan"), media_type="text/plain")


async def _bg_matched_scan() -> None:
    try:
        from matched.scanner import run_matched_scan
        summary = await run_matched_scan()
        logger.info("matched-scan: completado — %s", summary)
    except Exception as e:
        logger.error("matched-scan: error — %s", e, exc_info=True)


@app.post("/run-fdco-collect", dependencies=[Depends(verify_token)])
async def run_fdco_collect() -> StreamingResponse:
    """
    Descarga stats de corners/tarjetas de football-data.co.uk para todas las ligas.
    Guarda promedios por equipo en Firestore team_corner_stats.
    Ejecutar periódicamente (recomendado: cada 24h tras los partidos del día).
    """
    return StreamingResponse(_stream_job(_bg_fdco_collect, "fdco-collect"), media_type="text/plain")


@app.post("/run-fdco-team-matches", dependencies=[Depends(verify_token)])
async def run_fdco_team_matches_job(seasons: str = "current", dry_run: bool = True) -> StreamingResponse:
    """
    Ampliación de Tendencias (Fase 1): filas equipo-partido + porcentajes por mercado desde
    football-data.co.uk → fdco_team_matches / fdco_team_market_rates. Aislado del feed:
    no lo lee trend_finder ni toca team_corner_stats.

    Por defecto dry_run=true (calcula y cuenta, no escribe): escribir exige ?dry_run=false.
    seasons=current|previous|both — qué temporada escribe filas equipo-partido (para repartir
    la carga inicial en dos días). La última línea del stream es 'summary: {...}'.
    """
    if seasons not in ("current", "previous", "both"):
        raise HTTPException(status_code=400, detail="seasons debe ser current, previous o both")

    result: dict = {}

    async def _job() -> None:
        try:
            from collectors.fdco_team_matches import run_fdco_team_matches
            result.update(await run_fdco_team_matches(seasons=seasons, dry_run=dry_run))
        except Exception as e:
            logger.error("fdco-team-matches: error no controlado — %s", e, exc_info=True)
            result.update({"ok": False, "errors": [str(e)]})

    async def _stream():
        async for line in _stream_job(_job, "fdco-team-matches"):
            yield line
        if result:
            import json
            yield "summary: " + json.dumps(result, ensure_ascii=False) + "\n"

    return StreamingResponse(_stream(), media_type="text/plain")


@app.post("/run-eur-boxscores", dependencies=[Depends(verify_token)])
async def run_eur_boxscores_job(seasons: str = "", dry_run: bool = True, max_games: int = 0,
                                only_missing: bool = True, daily: bool = False) -> StreamingResponse:
    """
    Baloncesto en Tendencias (Fase 1): estadísticas de equipo por partido de Euroliga
    (feed incrowdsports + live.euroleague.net/api/Boxscore) → eur_games / eur_games_state.
    Aislado: no lo lee ningún analizador todavía.

    seasons: 'E2024,E2025,E2026' (vacío = las 3 últimas). dry_run=true por defecto (descarga,
    calcula y cuenta, no escribe). max_games: tope de boxscores por temporada (0 = todos).
    daily=true (fase 2, sports-eur-tennis-daily): sin seasons, solo la temporada en curso.
    La última línea del stream es 'summary: {...}' (solo agregados).
    """
    season_list = [s.strip().upper() for s in seasons.split(",") if s.strip()] or None
    if daily and not season_list:
        from collectors.euroleague_boxscores import daily_seasons
        season_list = daily_seasons()
    if season_list and not all(len(s) == 5 and s[0] == "E" and s[1:].isdigit() for s in season_list):
        raise HTTPException(status_code=400, detail="seasons: códigos tipo E2025 separados por comas")
    result: dict = {}

    async def _job() -> None:
        try:
            from collectors.euroleague_boxscores import run_eur_boxscores
            result.update(await run_eur_boxscores(season_list, dry_run=dry_run,
                                                  max_games=max_games, only_missing=only_missing))
        except Exception as e:
            logger.error("eur-boxscores: error no controlado — %s", e, exc_info=True)
            result.update({"ok": False, "errors": [str(e)]})

    async def _stream():
        async for line in _stream_job(_job, "eur-boxscores"):
            yield line
        if result:
            import json
            yield "summary: " + json.dumps(result, ensure_ascii=False) + "\n"

    return StreamingResponse(_stream(), media_type="text/plain")


@app.post("/run-nba-espn", dependencies=[Depends(verify_token)])
async def run_nba_espn_job(seasons: str = "", dry_run: bool = True, max_days: int = 0,
                           only_missing: bool = True, daily: bool = False) -> StreamingResponse:
    """
    Baloncesto en Tendencias: estadísticas de equipo por partido de la NBA desde ESPN (scoreboard
    + summary, sin clave) → nba_games / nba_games_state. Aislado: solo lo lee el backtest bp-v1.

    seasons: 'N2022,…,N2026' (vacío = de N2022 a la actual; N2025 = 2025-26). Solo de N2022 a la
    temporada actual (400 si no).
    dry_run=true por defecto (descarga, calcula y cuenta, no escribe; sin max_days, solo 5 días).
    max_days: tope de días por llamada (0 = sin tope). Lo que no da tiempo queda para la siguiente.
    daily=true (sports-eur-tennis-daily con NBA_ACTIVO=si): solo la temporada en curso, de ayer
    hacia atrás, como mucho 30 días.
    La última línea del stream es 'summary: {...}' (solo agregados).
    """
    from collectors.nba_espn import eligible_season, run_nba_espn
    season_list = [s.strip().upper() for s in seasons.split(",") if s.strip()] or None
    if season_list and not all(eligible_season(s) for s in season_list):
        raise HTTPException(status_code=400,
                            detail="seasons: códigos tipo N2025 separados por comas, de N2022 a la actual")
    return _stream_with_summary("nba-espn", run_nba_espn, seasons=season_list, dry_run=dry_run,
                                max_days=max(0, max_days), only_missing=only_missing, daily=daily)


@app.post("/run-tennis-data", dependencies=[Depends(verify_token)])
async def run_tennis_data_job(years: str = "", dry_run: bool = True, daily: bool = False) -> StreamingResponse:
    """
    Tenis en Tendencias (Fase 1): resultados ATP/WTA con juegos por set desde
    tennis-data.co.uk (enlaces leídos de alldata.php) → tennis_tournaments / tennis_data_state.
    Aislado: no lo lee ningún analizador todavía.

    years: '2024,2025,2026' o rangos '2019-2023' (vacío = los 3 últimos). dry_run=true por defecto.
    daily=true (fase 2): sin years, el año en curso (en enero también el anterior).
    La última línea del stream es 'summary: {...}' (solo agregados).
    """
    from collectors.tennis_data import parse_years
    try:
        year_list = parse_years(years)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"years: {e}")
    if daily and not year_list:
        from collectors.tennis_data import daily_years
        year_list = daily_years()
    result: dict = {}

    async def _job() -> None:
        try:
            from collectors.tennis_data import run_tennis_data
            result.update(await run_tennis_data(year_list, dry_run=dry_run))
        except Exception as e:
            logger.error("tennis-data: error no controlado — %s", e, exc_info=True)
            result.update({"ok": False, "errors": [str(e)]})

    async def _stream():
        async for line in _stream_job(_job, "tennis-data"):
            yield line
        if result:
            import json
            yield "summary: " + json.dumps(result, ensure_ascii=False) + "\n"

    return StreamingResponse(_stream(), media_type="text/plain")


@app.post("/run-trends", dependencies=[Depends(verify_token)])
async def run_trends() -> StreamingResponse:
    """
    Feed de tendencias estadísticas (sin cuotas/EV) → tema Telegram "Tendencias".
    Lee team_stats/team_corner_stats en solo-lectura, escribe únicamente en
    trend_signals — aislado del sistema de valor (predictions/shadow_trades/
    accuracy_log). Ejecutar tras /run-analyze y /run-fdco-collect del día.
    """
    return StreamingResponse(_stream_job(_bg_trend_finder, "trends"), media_type="text/plain")


@app.post("/run-trend-grade", dependencies=[Depends(verify_token)])
async def run_trend_grade() -> StreamingResponse:
    """
    Gradúa trend_signals pendientes contra match_results (series) y el CSV de
    football-data.co.uk (rolling). Escribe en trend_accuracy_log — separada
    de accuracy_log. Ejecutar diariamente, tras los partidos del día anterior.
    """
    return StreamingResponse(_stream_job(_bg_trend_grade, "trend-grade"), media_type="text/plain")


def _stream_with_summary(job_name: str, func, **kwargs) -> StreamingResponse:
    """Ejecuta func(**kwargs) (async, devuelve dict) con pings y una última línea 'summary: {...}'."""
    result: dict = {}

    async def _job() -> None:
        try:
            result.update(await func(**kwargs))
        except Exception as e:
            logger.error("%s: error no controlado — %s", job_name, e, exc_info=True)
            result.update({"ok": False, "errors": [str(e)]})

    async def _stream():
        async for line in _stream_job(_job, job_name):
            yield line
        if result:
            import json
            yield "summary: " + json.dumps(result, ensure_ascii=False, default=str) + "\n"

    return StreamingResponse(_stream(), media_type="text/plain")


@app.post("/run-match-preview-backtest", dependencies=[Depends(verify_token)])
async def run_match_preview_backtest_job(dry_run: bool = True, only: str = "") -> StreamingResponse:
    """Ficha de partido (mp-v1): backtest de la última temporada completa → etiquetas por
    mercado y liga en match_preview_metrics/mp-v1_backtest. dry_run=true por defecto.
    only=half: solo mitades, añadidas al doc sin tocar las etiquetas de los demás mercados."""
    from analyzers.match_preview_store import run_match_preview_backtest
    return _stream_with_summary("match-preview-backtest", run_match_preview_backtest, dry_run=dry_run, only=only)


@app.post("/run-women-backtest", dependencies=[Depends(verify_token)])
async def run_women_backtest_job(dry_run: bool = True) -> StreamingResponse:
    """Fútbol femenino (mp-w1): backtest con los datos de Highlightly (solo estadísticas) →
    match_preview_metrics/mp-w1_backtest, con las líneas y la dispersión que usarán las fichas.
    dry_run=true por defecto. El resumen solo lleva agregados por liga y mercado."""
    from analyzers.match_preview_women_store import run_women_backtest
    return _stream_with_summary("women-backtest", run_women_backtest, dry_run=dry_run)


@app.post("/run-cup-previews", dependencies=[Depends(verify_token)])
async def run_cup_previews_job(dry_run: bool = True, highlightly: bool = True) -> StreamingResponse:
    """Copas (mp-v1-cups): fichas de los próximos 3 días en match_previews_cups. Lista de cruces:
    cada (copa, día) se lista una vez en Highlightly al entrar en la ventana (tope propio: 30 al
    día con el plan PRO, 12 después). dry_run=true por defecto: no escribe fichas, pero guarda el
    listado nuevo para no repetirlo. Resumen solo con recuentos."""
    from analyzers.match_preview_cups_live import run_cup_previews
    return _stream_with_summary("cup-previews", run_cup_previews, dry_run=dry_run, highlightly=highlightly)


@app.post("/run-uefa-previews", dependencies=[Depends(verify_token)])
async def run_uefa_previews_job(dry_run: bool = True, highlightly: bool = True) -> StreamingResponse:
    """Europa (mp-e1): fichas de los próximos 3 días en match_previews_uefa (CL, EL y ECL; la ECL
    sin graduar tras el PRO). Lista de partidos: cada (id, día) se lista una vez en Highlightly
    (tope propio: 15 al día con PRO, 6 después). Sin match_preview_metrics/mp-e1_backtest no escribe
    fichas. dry_run=true por defecto: no escribe fichas, pero guarda el listado nuevo. Resumen solo
    con recuentos."""
    from analyzers.match_preview_uefa_live import run_uefa_previews
    return _stream_with_summary("uefa-previews", run_uefa_previews, dry_run=dry_run, highlightly=highlightly)


@app.post("/run-basket-previews", dependencies=[Depends(verify_token)])
async def run_basket_previews_job(dry_run: bool = True, days: int = 3, league: str = "EUR") -> StreamingResponse:
    """Baloncesto (bp-v1, Euroliga): fichas de los próximos `days` días en match_previews_basket.
    Calendario: feed de la Euroliga (sin clave); historial: eur_games. Líneas y etiquetas de
    match_preview_metrics/bp-v1-EUR_backtest: sin ese documento no escribe fichas (aviso, no fallo).
    dry_run=true por defecto. Resumen solo con recuentos e ids."""
    if not 1 <= days <= 3:
        raise HTTPException(status_code=400, detail="days 1-3")
    from analyzers.basket_preview_live import HISTORY_COLL, run_basket_previews
    league = league.upper()
    if league not in HISTORY_COLL:
        raise HTTPException(status_code=400, detail="league: EUR, NBA o ACB")
    return _stream_with_summary("basket-previews", run_basket_previews, dry_run=dry_run, days=days, league=league)


@app.post("/run-basket-grade", dependencies=[Depends(verify_token)])
async def run_basket_grade_job(dry_run: bool = True, league: str = "EUR") -> StreamingResponse:
    """Baloncesto (bp-v1, Euroliga): gradúa las fichas congeladas con eur_games (lo baja la tarea
    diaria de las 06:30 UTC) → match_preview_grades_basket y match_preview_metrics/bp-v1-EUR_live.
    dry_run=true por defecto. Resumen solo con recuentos."""
    from analyzers.basket_preview_live import HISTORY_COLL, run_basket_grade
    league = league.upper()
    if league not in HISTORY_COLL:
        raise HTTPException(status_code=400, detail="league: EUR, NBA o ACB")
    return _stream_with_summary("basket-grade", run_basket_grade, dry_run=dry_run, league=league)


@app.post("/run-women-previews", dependencies=[Depends(verify_token)])
async def run_women_previews_job(dry_run: bool = True, days: int = 3, highlightly: bool = True) -> StreamingResponse:
    """Fútbol femenino (mp-w1): fichas "solo referencia" de los próximos `days` días en
    match_previews_women. Lista de partidos: un listado de temporada por liga en Highlightly cada
    20 h como mucho (tope propio: 30 al día con el plan PRO, 12 después). dry_run=true por defecto:
    no escribe fichas, pero guarda el listado nuevo para no repetirlo. Resumen solo con recuentos."""
    if not 1 <= days <= 3:
        raise HTTPException(status_code=400, detail="days 1-3")
    from analyzers.match_preview_women_live import run_women_previews
    return _stream_with_summary("women-previews", run_women_previews, dry_run=dry_run, days=days,
                                highlightly=highlightly)


@app.post("/run-women-grade", dependencies=[Depends(verify_token)])
async def run_women_grade_job(dry_run: bool = True) -> StreamingResponse:
    """Fútbol femenino (mp-w1): gradúa las fichas congeladas con las estadísticas del
    mantenimiento diario de Highlightly → match_preview_grades_women y mp-w1_live. dry_run=true
    por defecto. Resumen solo con recuentos."""
    from analyzers.match_preview_women_live import run_women_grade
    return _stream_with_summary("women-grade", run_women_grade, dry_run=dry_run)


@app.post("/run-match-previews", dependencies=[Depends(verify_token)])
async def run_match_previews_job(dry_run: bool = True, days: int = 3, highlightly: bool = False,
                                 hl_max: int = 3, hl_divs: str = "") -> StreamingResponse:
    """Ficha de partido (mp-v1): una ficha por partido de los próximos `days` días en
    match_previews; se recalcula si cambia y se congela 2 h antes del inicio. dry_run=true por
    defecto. highlightly=true gasta como mucho hl_max peticiones de la reserva manual;
    hl_divs="SP2" (separadas por comas) limita Highlightly a esas ligas."""
    if not 1 <= days <= 3 or not 0 <= hl_max <= 10:
        raise HTTPException(status_code=400, detail="days 1-3 y hl_max 0-10")
    from collectors.fdco_team_matches import MAIN_DIVS
    divs = frozenset(d.strip().upper() for d in hl_divs.split(",") if d.strip()) or None
    if divs and not divs <= set(MAIN_DIVS):
        raise HTTPException(status_code=400, detail=f"hl_divs: solo {sorted(MAIN_DIVS)}")
    from analyzers.match_preview_store import run_match_previews
    return _stream_with_summary("match-previews", run_match_previews, dry_run=dry_run, days=days,
                                highlightly=highlightly, hl_max=hl_max, hl_divs=divs)


@app.get("/match-previews/web", dependencies=[Depends(verify_token)])
async def match_previews_web(days: int = 7) -> JSONResponse:
    """Solo lectura: fichas de los próximos `days` días (y las empezadas hace <2 h) en el formato
    de la web de Tendencias. Lo descarga trends-web-publish; no escribe nada."""
    from analyzers.match_preview_store import build_web_export
    days = max(1, min(days, 14))
    try:
        data = await asyncio.to_thread(build_web_export, None, days)
    except Exception:
        logger.error("match-previews/web: error leyendo match_previews", exc_info=True)
        raise HTTPException(status_code=500, detail="error leyendo match_previews")
    return JSONResponse(content=data)


@app.post("/run-hl-load", dependencies=[Depends(verify_token)])
async def run_hl_load_job(job: str, dry_run: bool = True, max_requests: int = 2000,
                          leagues: str = "") -> StreamingResponse:
    """Carga de Highlightly del mes PRO (solo estadísticas para la web de Tendencias; no la usa
    el motor de apuestas). job = nt | women | women_probe | players | maint (mantenimiento diario,
    tope propio de 50 al día) | cups (copas: cruces entre equipos de las 8 ligas) | uefa_probe (sondeo
    de ids de CL/EL/ECL, ≤ 9 peticiones) | uefa (Europa: todos los partidos de UEFA_SEASONS) | league_ids
    (listado por temporada de las ligas con CSV → hl_league_listing, mapa de ids de Europa) | uefa_players
    (box score de los partidos de Europa ya guardados → hl_uefa_match_players). dry_run=true
    por defecto: solo lista y cuenta. leagues: ids de ligas femeninas extra, separados por comas."""
    import re
    from collectors.highlightly_loader import run_hl_load
    jobs = ("nt", "women", "women_probe", "players", "players_v2", "maint", "cups", "uefa_probe", "uefa",
            "league_ids", "uefa_players")
    if job not in jobs:
        raise HTTPException(status_code=400, detail="job = " + " | ".join(jobs))
    if leagues and not re.fullmatch(r"\d+(,\d+)*", leagues):
        raise HTTPException(status_code=400, detail="leagues: ids separados por comas")
    ids = [int(x) for x in leagues.split(",")] if leagues else None
    return _stream_with_summary(f"hl-load-{job}", run_hl_load, job=job, dry_run=dry_run,
                                max_requests=max(0, min(max_requests, 3000)), leagues=ids)


@app.post("/run-hlb-load", dependencies=[Depends(verify_token)])
async def run_hlb_load_job(dry_run: bool = True, max_requests: int = 90, league_id: int = 0,
                           seasons: str = "") -> StreamingResponse:
    """ACB con Highlightly BALONCESTO (plan gratuito, cuota propia 'highlightly_basketball',
    100/día con 10 de reserva; separada de la de fútbol). Solo estadísticas para Tendencias →
    hlb_games / hlb_load_state. dry_run=true por defecto: lista y cuenta (≤ 4 peticiones por
    temporada), no escribe ni pide detalle. league_id: id de la ACB (0 = ACB_LEAGUE_ID, que sale
    de la sonda). seasons: años de inicio separados por comas (vacío = la actual y las 3 anteriores)."""
    import re
    from collectors.highlightly_basket import HLB_DAILY_LIMIT, run_hlb_load
    if seasons and not re.fullmatch(r"\d{4}(,\d{4})*", seasons):
        raise HTTPException(status_code=400, detail="seasons: años tipo 2025 separados por comas")
    years = [int(x) for x in seasons.split(",")] if seasons else None
    return _stream_with_summary("hlb-load", run_hlb_load, league_id=league_id or None, seasons=years,
                                dry_run=dry_run, max_requests=max(0, min(max_requests, HLB_DAILY_LIMIT)))


@app.post("/run-match-preview-grade", dependencies=[Depends(verify_token)])
async def run_match_preview_grade_job(dry_run: bool = True) -> StreamingResponse:
    """Ficha de partido (mp-v1): gradúa las fichas congeladas contra el CSV de resultados →
    match_preview_grades y match_preview_metrics/mp-v1_live. dry_run=true por defecto."""
    from analyzers.match_preview_store import run_match_preview_grade
    return _stream_with_summary("match-preview-grade", run_match_preview_grade, dry_run=dry_run)


@app.get("/api/oddsapiio-coverage", dependencies=[Depends(verify_token)])
async def api_oddsapiio_coverage() -> dict:
    """
    Diagnóstico de cobertura de odds-api.io para baloncesto y tenis.
    Prueba los sport slugs disponibles, lista eventos por deporte y verifica
    qué mercados devuelve /odds/multi para un evento de muestra.
    Requiere X-Cloud-Token.
    """
    import httpx as _hx
    from shared.config import ODDSAPIIO_KEY as _key

    _BASE = "https://api.odds-api.io/v3"
    out: dict = {"key_configured": bool(_key), "sports": {}, "basketball": {}, "tennis": {}}

    if not _key:
        out["error"] = "ODDSAPIIO_KEY no configurada en este entorno"
        return out

    async with _hx.AsyncClient(timeout=20.0) as _cli:

        # ── 1. Catálogo de deportes (sin auth) ─────────────────────────────────
        try:
            r = await _cli.get(f"{_BASE}/sports")
            if r.status_code == 200:
                raw = r.json()
                sports = raw if isinstance(raw, list) else raw.get("data", raw.get("sports", []))
                out["sports"] = {
                    "count": len(sports),
                    "slugs": [s.get("slug") or s.get("key") or s.get("id") for s in sports],
                }
            else:
                out["sports"] = {"error": f"HTTP {r.status_code}", "body": r.text[:200]}
        except Exception as _e:
            out["sports"] = {"error": str(_e)}

        # ── 2. Baloncesto — probar slugs conocidos ──────────────────────────────
        for _slug in ("basketball", "nba", "basketball_nba", "usa-nba"):
            try:
                r = await _cli.get(f"{_BASE}/events", params={"apiKey": _key, "sport": _slug})
                if r.status_code == 429:
                    out["basketball"][_slug] = {"status": "429_rate_limit"}
                    break
                if r.status_code != 200:
                    out["basketball"][_slug] = {"status": f"HTTP {r.status_code}", "body": r.text[:150]}
                    continue
                raw = r.json()
                events = raw if isinstance(raw, list) else raw.get("data", raw.get("events", []))
                leagues_seen = list({
                    str((ev.get("league") or {}).get("name") or
                        ev.get("competitionName") or ev.get("tournament") or
                        ev.get("sport_title") or "?")
                    for ev in events[:30]
                })
                out["basketball"][_slug] = {
                    "status": "ok",
                    "event_count": len(events),
                    "leagues": sorted(leagues_seen)[:15],
                    "sample_event_fields": list(events[0].keys()) if events else [],
                }
                # Si encontramos eventos, pedir odds de muestra y salir del loop
                if events:
                    _eid = str(events[0].get("id") or events[0].get("eventId") or "")
                    if _eid:
                        r2 = await _cli.get(f"{_BASE}/odds/multi", params={
                            "apiKey": _key,
                            "eventIds": _eid,
                            "bookmakers": "Bet365,Unibet",
                            "markets": "h2h,totals,spreads,btts",
                        })
                        if r2.status_code == 200:
                            raw2 = r2.json()
                            items2 = raw2 if isinstance(raw2, list) else raw2.get("data", raw2.get("odds", []))
                            out["basketball"]["odds_sample"] = {
                                "event_id": _eid,
                                "status": "ok",
                                "items": len(items2),
                                "markets_found": list({
                                    mkt.get("name") or mkt.get("key") or mkt.get("type")
                                    for item in items2
                                    for bkm in (item.get("bookmakers") or {}).values()
                                        if isinstance((item.get("bookmakers") or {}), dict)
                                    for mkt in (bkm if isinstance(bkm, list) else [bkm])
                                    if isinstance(mkt, dict)
                                }) if items2 else [],
                                "raw_sample": items2[:1] if items2 else raw2,
                            }
                        else:
                            out["basketball"]["odds_sample"] = {
                                "status": f"HTTP {r2.status_code}", "body": r2.text[:300]
                            }
                    break
            except Exception as _e:
                out["basketball"][_slug] = {"error": str(_e)}

        # ── 3. Tenis — probar slugs conocidos ──────────────────────────────────
        for _slug in ("tennis", "tennis_atp", "tennis-atp", "atp"):
            try:
                r = await _cli.get(f"{_BASE}/events", params={"apiKey": _key, "sport": _slug})
                if r.status_code == 429:
                    out["tennis"][_slug] = {"status": "429_rate_limit"}
                    break
                if r.status_code != 200:
                    out["tennis"][_slug] = {"status": f"HTTP {r.status_code}", "body": r.text[:150]}
                    continue
                raw = r.json()
                events = raw if isinstance(raw, list) else raw.get("data", raw.get("events", []))
                leagues_seen = list({
                    str((ev.get("league") or {}).get("name") or
                        ev.get("competitionName") or ev.get("tournament") or
                        ev.get("sport_title") or "?")
                    for ev in events[:30]
                })
                out["tennis"][_slug] = {
                    "status": "ok",
                    "event_count": len(events),
                    "leagues": sorted(leagues_seen)[:15],
                    "sample_event_fields": list(events[0].keys()) if events else [],
                }
                if events:
                    break
            except Exception as _e:
                out["tennis"][_slug] = {"error": str(_e)}

    return out


@app.post("/clear-odds-cache", dependencies=[Depends(verify_token)])
async def clear_odds_cache() -> dict:
    """
    Limpia los cachés en memoria de odds-api.io (_EVENT_CACHE, _SPORT_EVENTS_CACHE, _SPORTS_CACHE).
    Útil para forzar reintento inmediato tras un rate limit 429 sin esperar el TTL.
    Requiere X-Cloud-Token. El caché es solo en memoria — se limpia solo en cold starts.
    """
    from collectors.odds_apiio_client import clear_caches
    result = clear_caches()
    return {"ok": True, **result}


@app.post("/admin/cleanup-stale", dependencies=[Depends(verify_token)])
async def admin_cleanup_stale() -> dict:
    """
    Limpieza on-demand de datos stale:
    - upcoming_matches FINISHED/SCHEDULED con fecha >48h → borrados
    - predictions result=None con match_date >48h → marcadas expired
    - odds_cache sin partido activo en upcoming_matches → borradas
    Útil tras el fin de una serie de Playoffs para limpiar señales de cuota obsoletas.
    """
    try:
        del_upcoming = await _cleanup_stale_upcoming()
        del_preds    = await _cleanup_stale_predictions()
        del_odds     = await _cleanup_stale_odds_cache()
        logger.info(
            "admin.cleanup-stale: upcoming=%d, predictions=%d, odds_cache=%d",
            del_upcoming, del_preds, del_odds,
        )
        return {
            "ok": True,
            "upcoming_deleted": del_upcoming,
            "predictions_expired": del_preds,
            "odds_cache_deleted": del_odds,
        }
    except Exception as e:
        logger.error("admin.cleanup-stale: error — %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/test-nba", dependencies=[Depends(verify_token)])
async def test_nba() -> dict:
    """
    Verifica que api-basketball.p.rapidapi.com responde.
    Llama GET /games?date=hoy y devuelve status + primeros 2 partidos.
    """
    from collectors.api_sports_client import _request, _current_basketball_season, NBA_LEAGUE_ID
    today = __import__("datetime").date.today().isoformat()
    host = "api-basketball.p.rapidapi.com"
    season = _current_basketball_season()
    data = await _request(host, "/games", {"date": today, "league": NBA_LEAGUE_ID, "season": season})
    if data is None:
        return {"ok": False, "error": "sin respuesta — verificar key o host"}
    games = data.get("response", [])
    return {
        "ok": True,
        "host": host,
        "total": len(games),
        "sample": games[:2],
    }


@app.get("/test-betfair", dependencies=[Depends(verify_token)])
async def test_betfair() -> dict:
    """
    DESACTIVADO — Betfair bloquea IPs de datacenter GCP con 403 en su WAF antifraude.
    El login solo funciona desde IP residencial. Código conservado para proxy futuro.
    Cuenta: pejofeve@hotmail.com · App Key: BETFAIR_APP_KEY configurada en Cloud Run.
    Para reactivar: añadir proxy residencial de pago (Bright Data / Oxylabs) al cliente.
    """
    return {
        "ok": False,
        "disabled": True,
        "reason": (
            "Betfair bloquea IPs de datacenter GCP en su WAF antifraude. "
            "403 Forbidden en identitysso.betfair.es/api/login independientemente de headers/User-Agent. "
            "Login verificado funcional desde IP residencial (scripts/get_betfair_appkey.py). "
            "Cuenta activa: pejofeve@hotmail.com. BETFAIR_APP_KEY configurada en Cloud Run. "
            "Reactivar cuando se disponga de proxy residencial de pago."
        ),
    }

    # -- código desactivado — conservado para reactivación con proxy --
    from datetime import date as _date  # noqa: F811, E402
    from clients.betfair_client import BetfairClient  # noqa: F811, E402

    client = BetfairClient()

    if not client._app_key:
        return {"ok": False, "error": "BETFAIR_APP_KEY no configurada en env vars"}

    # 1. Login
    try:
        await client._login()
    except Exception as e:
        return {"ok": False, "step": "login", "error": str(e)}

    # 2. Listar primeros eventos de fútbol de hoy
    today = _date.today()
    try:
        events = await client._call("listEvents", {
            "filter": {
                "eventTypeIds": ["1"],
                "marketStartTime": {
                    "from": f"{today}T00:00:00Z",
                    "to":   f"{today}T23:59:59Z",
                },
            }
        }) or []
    except Exception as e:
        return {"ok": False, "step": "listEvents", "error": str(e)}

    if not events:
        return {"ok": True, "login": "OK", "events_today": 0, "note": "Sin eventos de fútbol hoy en Betfair"}

    # Tomar el primer evento
    first = events[0]["event"]
    event_id   = first["id"]
    event_name = first.get("name", "")

    # 3. Mercado MATCH_ODDS
    try:
        market = await client.get_match_odds_market(event_id)
    except Exception as e:
        return {"ok": False, "step": "listMarketCatalogue", "event": event_name, "error": str(e)}

    if not market:
        return {
            "ok": True, "login": "OK",
            "events_today": len(events),
            "first_event": event_name,
            "match_odds": None,
            "note": "Evento encontrado pero sin mercado MATCH_ODDS",
        }

    # 4. Precios + liquidez
    try:
        runners_book = await client.get_market_book(market["marketId"])
    except Exception as e:
        return {"ok": False, "step": "listMarketBook", "error": str(e)}

    runner_names = {r["selectionId"]: r["runnerName"] for r in market["runners"]}
    runners_out = []
    for runner in runners_book:
        liquid, metrics = client.is_liquid(runner)
        ex = runner.get("ex", {})
        runners_out.append({
            "name":             runner_names.get(runner["selectionId"], str(runner["selectionId"])),
            "status":           runner.get("status"),
            "liquid":           liquid,
            "best_back":        metrics["best_back"],
            "best_lay":         metrics["best_lay"],
            "total_back_size":  metrics["total_back_size"],
            "spread_pct":       metrics["spread_pct"],
            "available_to_back": ex.get("availableToBack", [])[:3],
            "available_to_lay":  ex.get("availableToLay",  [])[:1],
        })

    return {
        "ok":           True,
        "login":        "OK",
        "events_today": len(events),
        "event_name":   event_name,
        "event_id":     event_id,
        "market_id":    market["marketId"],
        "runners":      runners_out,
        "events_sample": [e["event"]["name"] for e in events[:5]],
    }


@app.get("/test-tennis", dependencies=[Depends(verify_token)])
async def test_tennis() -> dict:
    """
    Verifica que tennisapi1.p.rapidapi.com responde.
    Llama /tournaments y devuelve status + primeros 2 torneos.
    """
    from collectors.tennis_collector import _request as tennis_request
    data = await tennis_request("/atp/tournaments")
    if data is None:
        return {"ok": False, "error": "sin respuesta — verificar key o host en tennisapi1"}
    results = data.get("results", data.get("tournaments", data if isinstance(data, list) else []))
    return {
        "ok": True,
        "host": "tennisapi1.p.rapidapi.com",
        "endpoint": "/atp/tournaments",
        "total": len(results) if isinstance(results, list) else "?",
        "sample": results[:2] if isinstance(results, list) else results,
    }


@app.get("/api/corners-signals")
async def get_corners_signals(league: str = "PD", days: int = 3) -> dict:
    """
    Devuelve señales de corners/tarjetas generadas en los últimos N días.
    Parámetros: league (código interno, e.g. PD), days (1-7).
    """
    from shared.firestore_client import col
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=min(days, 7))).isoformat()
    try:
        docs = (
            col("corners_signals")
            .where(filter=FieldFilter("generated_at", ">=", cutoff))
            .limit(50)
            .stream()
        )
        results = [d.to_dict() for d in docs]
        return {"count": len(results), "signals": results}
    except Exception as e:
        return {"count": 0, "signals": [], "error": str(e)}


# ---------------------------------------------------------------------------
# Background tasks
# ---------------------------------------------------------------------------

async def _bg_collect() -> None:
    """
    Pipeline de recoleccion completo.
    Orden: deportes rápidos primero para garantizar que no los bloquee
    el rate-limit de football-data.org (10 req/min, ~20-25 min para 88 partidos).
    """
    try:
        logger.info("collect: iniciando pipeline")
        start = datetime.now(timezone.utc)

        # --- 1. Baloncesto (rápido, sin rate-limit severo) ---
        await _collect_basketball_enhanced()

        # --- 2. Tenis (rápido) ---
        await _collect_tennis()

        # --- 3. Otros deportes (Basketball API, NFL, etc.) ---
        await _collect_other_sports()

        # --- 4. Fútbol extra (AllSports: NL, WCQ, Argentina, Copa Sud) ---
        await _collect_allsports_football()

        # --- 5. Fútbol europeo (football-data.org — lento, rate-limit 10 req/min) ---
        await _collect_football()

        # --- 5b. Mundial 2026 (Sofascore — selecciones nacionales) ---
        await _collect_wc2026()

        # --- 5c. CL/EL/ECL (allsportsapi2 — football-data free no las cubre) ---
        await _collect_uefa()

        # --- 6. Clasificaciones domésticas (flags motivacionales para MOTIVATION_CHECK) ---
        await _collect_standings()

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        _status["last_collect"] = datetime.now(timezone.utc).isoformat()
        logger.info("collect: completado en %.1fs", elapsed)

        # Limpieza de datos stale (no bloquea el pipeline si falla)
        try:
            del_upcoming = await _cleanup_stale_upcoming()
            del_preds    = await _cleanup_stale_predictions()
            del_odds     = await _cleanup_stale_odds_cache()
            logger.info(
                "collect.cleanup: upcoming=%d expirados, predictions=%d expiradas, odds_cache=%d eliminados",
                del_upcoming, del_preds, del_odds,
            )
        except Exception as exc:
            logger.warning("collect.cleanup: error no crítico — %s", exc)

    except Exception as e:
        logger.error("collect: error no controlado — %s", e, exc_info=True)


async def _cleanup_stale_upcoming() -> int:
    """
    Elimina de upcoming_matches partidos que ya no son relevantes:
    1. FINISHED/PAUSED con match_date > 48h de antigüedad (evaluados por learning engine)
    2. SCHEDULED/TIMED con match_date > 48h de antigüedad (partidos ya jugados sin actualizar
       status — ocurre con ligas eliminadas de SUPPORTED_FOOTBALL_LEAGUES como CLI/PPL, y con
       partidos de fases eliminatorias cuyo status no se actualiza al no re-colectarse)
    3. Estados de odds-api.io (settled/pending/LIVE/IN_PLAY/CANCELLED) con match_date > 48h.
       No estaban contemplados: el colector de tenis escribe 'settled'/'pending' en minúscula
       y esos docs no encajaban en ninguna de las dos listas anteriores, así que NUNCA se
       borraban. Resultado: 26.000 docs acumulados (99% tenis) que analyze recorría en cada
       ciclo. Con la lista completa, la cola se drena en unos pocos runs.
    Devuelve el número de documentos eliminados.
    """
    from shared.firestore_client import col, get_client

    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)

    def _stale(doc) -> bool:
        """True si el partido ya pasó el cutoff (docs sin fecha legible se conservan)."""
        match_date = (doc.to_dict() or {}).get("match_date")
        if not match_date:
            return False
        if isinstance(match_date, str):
            try:
                from datetime import datetime as _dt
                match_date = _dt.fromisoformat(match_date.replace("Z", "+00:00"))
            except ValueError:
                return False
        if hasattr(match_date, "tzinfo") and match_date.tzinfo is None:
            match_date = match_date.replace(tzinfo=timezone.utc)
        return match_date < cutoff

    # Estados terminales + los programados que se quedaron sin actualizar. Se consultan en
    # grupos porque el operador `in` de Firestore está limitado a 10 valores.
    _STATUS_GROUPS = (
        ["FINISHED", "PAUSED"],                        # football-data.org, terminal
        ["SCHEDULED", "TIMED"],                        # programados que ya se jugaron
        ["settled", "pending", "CANCELLED"],           # odds-api.io, terminal/limbo
        ["LIVE", "IN_PLAY"],                           # en juego que nunca cerró
    )

    # Solo los candidatos por fecha (13-dic, cuota gratis de Firestore: antes se leían todos los docs
    # de esos estados, ~1.100 por pasada, para borrar unas decenas). match_date puede ser texto ISO o
    # fecha: una consulta por tipo (cada rango solo casa con su tipo). El texto se corta un día por
    # encima del corte y _stale decide con la hora exacta, como antes; el estado se filtra aquí.
    statuses = {s for g in _STATUS_GROUPS for s in g}
    stale_refs = []
    seen: set[str] = set()
    for bound in ((cutoff + timedelta(days=1)).date().isoformat(), cutoff):
        if len(stale_refs) >= _STALE_CLEANUP_MAX_DELETES:
            break
        try:
            docs = (
                col("upcoming_matches")
                .where(filter=FieldFilter("match_date", "<", bound))
                .stream()
            )
            for doc in docs:
                if doc.id in seen:
                    continue
                seen.add(doc.id)
                if (doc.to_dict() or {}).get("status") in statuses and _stale(doc):
                    stale_refs.append(doc.reference)
                    if len(stale_refs) >= _STALE_CLEANUP_MAX_DELETES:
                        break
        except Exception as exc:
            logger.warning("_cleanup_stale_upcoming: error leyendo por fecha (%s) — %s",
                           type(bound).__name__, exc)

    if not stale_refs:
        return 0

    # Borrado por lotes: uno a uno son ~30ms por doc y con el backlog de tenis (>20k)
    # se comía el presupuesto entero del collect.
    client = get_client()
    deleted = 0
    for start in range(0, len(stale_refs), _FIRESTORE_BATCH_SIZE):
        chunk = stale_refs[start:start + _FIRESTORE_BATCH_SIZE]
        try:
            batch = client.batch()
            for ref in chunk:
                batch.delete(ref)
            batch.commit()
            deleted += len(chunk)
        except Exception as exc:
            logger.warning(
                "_cleanup_stale_upcoming: error borrando lote de %d — %s", len(chunk), exc
            )

    if len(stale_refs) >= _STALE_CLEANUP_MAX_DELETES:
        logger.info(
            "_cleanup_stale_upcoming: alcanzado el tope de %d borrados en este ciclo — "
            "el resto se limpia en los siguientes",
            _STALE_CLEANUP_MAX_DELETES,
        )
    return deleted


async def _cleanup_stale_predictions() -> int:
    """
    Marca como result='expired' predicciones con match_date >48h de antigüedad y result=None.
    Previene que odds-check genere alertas de cuota para partidos ya terminados o series cerradas.
    Devuelve número de predicciones expiradas.
    """
    from shared.firestore_client import col

    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
    updated = 0

    try:
        pending_docs = list(
            col("predictions")
            .where(filter=FieldFilter("result", "==", None))
            .limit(500)
            .stream()
        )
    except Exception as exc:
        logger.warning("_cleanup_stale_predictions: error leyendo predictions — %s", exc)
        return 0

    for doc in pending_docs:
        try:
            data = doc.to_dict()
            match_date = data.get("match_date")
            if not match_date:
                continue
            if isinstance(match_date, str):
                try:
                    match_date = datetime.fromisoformat(match_date.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if hasattr(match_date, "tzinfo") and match_date.tzinfo is None:
                match_date = match_date.replace(tzinfo=timezone.utc)
            if match_date < cutoff:
                doc.reference.update({"result": "expired"})
                updated += 1
        except Exception as exc:
            logger.warning("_cleanup_stale_predictions: error marcando %s — %s", doc.id, exc)

    return updated


async def _cleanup_stale_odds_cache() -> int:
    """
    Elimina entradas de odds_cache cuyo match_id no está en upcoming_matches activos (SCHEDULED/TIMED).
    Previene que odds-check procese cuotas de partidos ya terminados o series cerradas.
    Devuelve número de docs eliminados.
    """
    from shared.firestore_client import col

    # Obtener match_ids activos
    try:
        active_ids: set[str] = set()
        upcoming_docs = list(
            col("upcoming_matches")
            .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
            .stream()
        )
        for d in upcoming_docs:
            mid = str(d.to_dict().get("match_id", ""))
            if mid:
                active_ids.add(mid)
    except Exception as exc:
        logger.warning("_cleanup_stale_odds_cache: error leyendo upcoming_matches — %s", exc)
        return 0

    # Borrar entradas huérfanas
    try:
        odds_docs = list(col("odds_cache").limit(1000).stream())
    except Exception as exc:
        logger.warning("_cleanup_stale_odds_cache: error leyendo odds_cache — %s", exc)
        return 0

    deleted = 0
    for doc in odds_docs:
        data = doc.to_dict()
        fixture_id = str(data.get("fixture_id") or doc.id)
        if fixture_id not in active_ids:
            try:
                doc.reference.delete()
                deleted += 1
            except Exception as exc:
                logger.warning("_cleanup_stale_odds_cache: error borrando %s — %s", doc.id, exc)

    return deleted


# Caché de football-data.org (10 peticiones/min) en el collect, 2 pasadas al día (05:30 y 17:30).
# Con 6 h nunca había caché entre pasadas: 3 peticiones por partido (2 equipos + H2H), unos 0,35 min
# por partido, y con jornada completa (80-90 partidos) el paso de fútbol pasaba de 35 min y el
# collect se cortaba a los 40 (logs 6-17 nov 2026).
#  - Equipos: solo si han jugado desde la última descarga (collectors/team_refresh.py; 18-nov:
#    con 20 h fijas, 105 partidos dieron ~29 min de fútbol y 38 de collect).
#  - H2H: 7 días. Solo cambia cuando esos dos equipos se enfrentan.
H2H_TTL_H = 7 * 24


async def _stats_updated_at(collection: str, doc_id: str):
    """updated_at del doc (None si no existe o no se puede leer)."""
    from shared.firestore_client import col
    try:
        doc = col(collection).document(doc_id).get()
        return (doc.to_dict() or {}).get("updated_at") if doc.exists else None
    except Exception:
        return None


async def _is_stats_fresh(collection: str, doc_id: str, ttl_hours: int) -> bool:
    """True si el doc existe en Firestore y updated_at tiene menos de ttl_hours."""
    from shared.firestore_client import col
    try:
        doc = col(collection).document(doc_id).get()
        if not doc.exists:
            return False
        updated_at = doc.to_dict().get("updated_at")
        if not updated_at:
            return False
        if hasattr(updated_at, "tzinfo") and updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - updated_at) < timedelta(hours=ttl_hours)
    except Exception:
        return False


async def _collect_football() -> None:
    """
    Recolecta partidos de futbol europeo via football-data.org.
    Equipos: solo los que han jugado desde la última descarga (collectors/team_refresh.py).
    H2H: caché de 7 días.
    Rate limit: RATE_LIMIT_DELAY=6.5s ya integrado en cada llamada HTTP.
    """
    from collectors.football_api import (
        current_season_start_year, get_upcoming_matches, get_team_stats, get_h2h,
    )
    from collectors.firestore_writer import (
        save_upcoming_matches, save_team_stats, save_h2h, stored_raw_match_count,
    )
    from shared.config import MIN_MATCHES_TO_FIT

    # Re-siembra de histórico al cambiar de temporada: football-data.org acota por defecto a
    # la campaña en curso, así que en agosto devuelve 0 partidos y el Poisson se queda seco.
    # Cuando un equipo se queda por debajo del mínimo, se pide explícitamente la temporada
    # anterior. Es una llamada extra de 6,5s por equipo → con tope por run para no acercarse
    # al timeout de Cloud Run (1800s); el resto se completa en los siguientes ciclos.
    _prev_season = current_season_start_year() - 1
    _backfill_budget = _SEASON_BACKFILL_MAX_PER_RUN
    _backfilled = 0

    async def _team_history(team_id: int) -> list[dict]:
        """Partidos de la temporada en curso; si no bastan, re-siembra desde la anterior."""
        nonlocal _backfill_budget, _backfilled
        raw = await get_team_stats(team_id)
        if len(raw) >= MIN_MATCHES_TO_FIT or _backfill_budget <= 0:
            return raw
        if stored_raw_match_count(team_id) >= MIN_MATCHES_TO_FIT:
            return raw   # ya hay histórico guardado; save_team_stats lo fusiona
        _backfill_budget -= 1
        _backfilled += 1
        logger.info(
            "collect.football: equipo %d sin histórico suficiente (%d) — "
            "re-sembrando desde temporada %d",
            team_id, len(raw), _prev_season,
        )
        return raw + await get_team_stats(team_id, season=_prev_season)

    logger.info("collect.football: obteniendo partidos proximos 7 dias")
    matches = await get_upcoming_matches(days=7)

    if not matches:
        logger.warning("collect.football: ningun partido encontrado")
        return

    await save_upcoming_matches(matches)
    logger.info("collect.football: %d partidos guardados", len(matches))

    # Partidos terminados (últimos 30 días): antes del bucle, para saber quién ha jugado desde su
    # última descarga. Las mismas peticiones que ya se hacían después; se reutiliza abajo.
    from collectors.football_api import get_finished_matches
    from collectors.team_refresh import last_kickoff_by_team, needs_refresh
    finished: list[dict] = []
    try:
        finished = await get_finished_matches(days_back=30)
    except Exception:
        logger.error("collect.football: error leyendo partidos terminados", exc_info=True)
    last_played = last_kickoff_by_team(finished)
    _now_refresh = datetime.now(timezone.utc)
    refresh_reasons: dict[str, int] = {}

    async def _needs_team(team_id: int) -> bool:
        need, why = needs_refresh(await _stats_updated_at("team_stats", str(team_id)),
                                  last_played.get(team_id), bool(finished), _now_refresh)
        refresh_reasons[why] = refresh_reasons.get(why, 0) + 1
        return need

    team_ids_seen: set[int] = set()
    h2h_pairs_seen: set[tuple[int, int]] = set()
    skipped_teams = 0
    skipped_h2h = 0
    # Acumula partidos terminados de endpoints team-level (funciona para PD en tier gratuito).
    # La competición PD no aparece en get_finished_matches (competition-level, requiere tier pago)
    # pero /teams/{id}/matches?status=FINISHED sí devuelve resultados de PD.
    team_raw_elo: dict[str, dict] = {}  # match_id → match normalizado

    for match in matches:
        home_id = match.get("home_team_id")
        away_id = match.get("away_team_id")

        if not home_id or not away_id:
            continue

        # Stats equipo local
        if home_id not in team_ids_seen:
            try:
                if not await _needs_team(home_id):
                    logger.debug("collect.football: team_stats(%d) sin jugar desde la descarga — omitiendo", home_id)
                    skipped_teams += 1
                else:
                    raw_home = await _team_history(home_id)
                    await save_team_stats(home_id, raw_home)
                    for rm in raw_home:
                        mid = rm.get("match_id")
                        if mid and rm.get("goals_home") is not None and rm.get("goals_away") is not None:
                            team_raw_elo[mid] = rm
                team_ids_seen.add(home_id)
            except Exception:
                logger.error("collect.football: error stats equipo %d", home_id, exc_info=True)

        # Stats equipo visitante
        if away_id not in team_ids_seen:
            try:
                if not await _needs_team(away_id):
                    logger.debug("collect.football: team_stats(%d) sin jugar desde la descarga — omitiendo", away_id)
                    skipped_teams += 1
                else:
                    raw_away = await _team_history(away_id)
                    await save_team_stats(away_id, raw_away)
                    for rm in raw_away:
                        mid = rm.get("match_id")
                        if mid and rm.get("goals_home") is not None and rm.get("goals_away") is not None:
                            team_raw_elo[mid] = rm
                team_ids_seen.add(away_id)
            except Exception:
                logger.error("collect.football: error stats equipo %d", away_id, exc_info=True)

        # H2H (par canonico ordenado)
        pair = (min(home_id, away_id), max(home_id, away_id))
        if pair not in h2h_pairs_seen:
            try:
                pair_key = f"{pair[0]}_{pair[1]}"
                if await _is_stats_fresh("h2h_data", pair_key, ttl_hours=H2H_TTL_H):
                    logger.debug("collect.football: h2h(%s) cache vigente — omitiendo", pair_key)
                    skipped_h2h += 1
                else:
                    h2h_matches = await get_h2h(home_id, away_id)
                    await save_h2h(home_id, away_id, h2h_matches)
                h2h_pairs_seen.add(pair)
            except Exception:
                logger.error(
                    "collect.football: error H2H %d vs %d", home_id, away_id, exc_info=True
                )

    logger.info(
        "collect.football: %d equipos (%d cache), %d H2H (%d cache), %d re-sembrados temp %d",
        len(team_ids_seen), skipped_teams, len(h2h_pairs_seen), skipped_h2h,
        _backfilled, _prev_season,
    )
    logger.info("collect.football: equipos por motivo %s", refresh_reasons)

    # Actualizar resultados de partidos terminados (últimos 30 días; bajados antes del bucle)
    try:
        from collectors.firestore_writer import update_finished_matches
        updated = await update_finished_matches(finished)
        logger.info("RESULTS_UPDATE: %d partidos actualizados a FINISHED", updated)
    except Exception:
        logger.error("collect.football: error actualizando resultados FINISHED", exc_info=True)

    # Actualizar ELO ratings desde partidos terminados con resultado conocido.
    # Fuente 1: get_finished_matches (competition-level — cubre PL/BL1/SA/FL1 en tier gratuito).
    # Fuente 2: team_raw_elo (team-level — cubre PD y cualquier liga que no esté en Fuente 1).
    try:
        from enrichers.elo_rating import update_all_elos

        def _to_elo_entry(m: dict) -> dict:
            gh = m.get("goals_home", 0) or 0
            ga = m.get("goals_away", 0) or 0
            return {
                "home_team_id": m["home_team_id"],
                "away_team_id": m["away_team_id"],
                "result": "HOME_WIN" if gh > ga else "AWAY_WIN" if ga > gh else "DRAW",
                "date": m.get("date", ""),
            }

        finished_ids = {m["match_id"] for m in finished if m.get("match_id")}
        elo_matches = [
            _to_elo_entry(m) for m in finished
            if m.get("goals_home") is not None and m.get("goals_away") is not None
        ]
        # Añadir partidos de team-level que no están ya en competition-level
        extra = 0
        for mid, rm in team_raw_elo.items():
            if mid not in finished_ids:
                elo_matches.append(_to_elo_entry(rm))
                extra += 1
        if extra:
            logger.info("ELO_UPDATE: +%d partidos de team-level (PD u otras ligas sin tier)", extra)

        if elo_matches:
            await update_all_elos(elo_matches, source="collect_football")
            logger.info("ELO_UPDATE: %d partidos procesados en total", len(elo_matches))
        else:
            logger.info("ELO_UPDATE: sin partidos con resultado conocido")
    except Exception:
        logger.error("collect.football: error actualizando ELO ratings", exc_info=True)

    # Enriquecimiento Sofascore: xG real + form 20 partidos para CL, EL, ECL y ligas domésticas
    try:
        from collectors.sofascore_football import enrich_teams_sofascore
        await enrich_teams_sofascore(matches)
    except Exception:
        logger.warning("collect.football: Sofascore enrichment falló (no crítico)", exc_info=True)

    # Colección Sofascore-native: WSL, Liga F, UCL Femenina, Brasileirao
    try:
        from collectors.sofascore_football import collect_sofascore_native_games
        from collectors.firestore_writer import save_upcoming_matches
        native_games = await collect_sofascore_native_games()
        if native_games:
            await save_upcoming_matches(native_games)
            logger.info("collect.football: %d partidos nativos Sofascore guardados", len(native_games))
            await enrich_teams_sofascore(native_games)
    except Exception:
        logger.warning("collect.football: Sofascore native games falló (no crítico)", exc_info=True)


async def _collect_wc2026() -> None:
    """
    Colecta partidos WC 2026 vía Sofascore (primario) o The Odds API (fallback).
    No bloquea el pipeline si ambas fuentes fallan.
    """
    # Inicializar ELO FIFA para todas las selecciones WC 2026 (idempotente)
    try:
        from collectors.sofascore_wc import init_wc26_national_elos
        await init_wc26_national_elos()
    except Exception:
        logger.warning("collect.wc2026: init ELO FIFA falló (no crítico)", exc_info=True)

    try:
        from collectors.sofascore_wc import run_wc2026_collection
        from collectors.firestore_writer import save_upcoming_matches

        wc_matches = await run_wc2026_collection()
        if wc_matches:
            await save_upcoming_matches(wc_matches)
            logger.info("collect.wc2026: %d partidos WC 2026 guardados (sofascore)", len(wc_matches))
            return
        logger.warning("collect.wc2026: sofascore devolvió 0 partidos — intentando fallback Odds API")
    except Exception:
        logger.warning("collect.wc2026: sofascore falló — intentando fallback Odds API", exc_info=True)

    # Fallback: The Odds API soccer_fifa_world_cup
    try:
        wc_matches = await _collect_wc2026_from_odds_api()
        if wc_matches:
            from collectors.firestore_writer import save_upcoming_matches
            await save_upcoming_matches(wc_matches)
            logger.info("collect.wc2026: %d partidos WC 2026 guardados (odds-api fallback)", len(wc_matches))
        else:
            logger.warning("collect.wc2026: odds-api fallback también devolvió 0 partidos")
    except Exception:
        logger.warning("collect.wc2026: fallback Odds API falló (no crítico)", exc_info=True)


async def _collect_wc2026_from_odds_api() -> list[dict]:
    """
    Construye upcoming_matches WC26 desde The Odds API /events?sport=soccer_fifa_world_cup.
    Produce stubs mínimos compatibles con save_upcoming_matches — sin team_stats, solo fixture.
    """
    import httpx
    from datetime import datetime, timezone, timedelta

    api_key = None
    try:
        from shared.config import ODDS_API_KEY
        api_key = ODDS_API_KEY
    except Exception:
        pass
    if not api_key:
        import os
        api_key = os.environ.get("ODDS_API_KEY") or os.environ.get("THE_ODDS_API_KEY")
    if not api_key:
        logger.warning("collect.wc2026_odds: sin ODDS_API_KEY")
        return []

    now = datetime.now(timezone.utc)
    from_dt = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    to_dt = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            "https://api.the-odds-api.com/v4/sports/soccer_fifa_world_cup/events",
            params={"apiKey": api_key, "commenceTimeFrom": from_dt, "commenceTimeTo": to_dt},
        )

    if r.status_code != 200:
        logger.warning("collect.wc2026_odds: HTTP %d — %s", r.status_code, r.text[:200])
        return []

    events = r.json() if isinstance(r.json(), list) else []
    matches: list[dict] = []
    for ev in events:
        home = ev.get("home_team") or ""
        away = ev.get("away_team") or ""
        ev_id = ev.get("id") or ""
        commence = ev.get("commence_time") or ""
        if not home or not away or not ev_id:
            continue
        match_date = ""
        if commence:
            try:
                dt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
                match_date = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                match_date = commence[:16]
        matches.append({
            "match_id": f"WC26_OA_{ev_id}",
            "home_team": home,
            "away_team": away,
            "home_team_id": f"wc_{home.lower().replace(' ', '_')}",
            "away_team_id": f"wc_{away.lower().replace(' ', '_')}",
            "league": "WC26",
            "sport": "football",
            "source": "odds_api",
            "match_date": match_date,
            "status": "SCHEDULED",
        })

    logger.info("collect.wc2026_odds: %d partidos WC desde Odds API", len(matches))
    return matches


# Resultados UEFA: se piden si han pasado más de este intervalo desde la última lectura
# buena (marca en api_meta/uefa_results). Antes era un conjunto de horas UTC {0, 12}, pero
# GitHub Actions retrasa el cron de sports-collect (0 */6) y los ciclos reales caen hacia
# las 02:50/11:00/16:20/21:00 → en 10 días (15-25 sep 2026) no se pidió ni un resultado y
# CL/EL/ECL no graduaban por esta vía. Con 10 h salen ~2 lecturas al día pase lo que pase
# con el horario del cron.
_UEFA_RESULTS_MIN_INTERVAL = timedelta(hours=10)
_UEFA_RESULTS_META_DOC = "uefa_results"

# Ligas cuyos resultados NO actualizan el ELO. NL (selecciones): el ELO FIFA vive en
# team_elo/wc_<nombre> y _resolve_elo solo lo usa mientras team_elo/sf_<id> no exista; el
# primer resultado crearía sf_<id> desde 1500 y taparía para siempre el FIFA (Italia ~1850
# → ~1500). Hasta tener un arranque del ELO de selecciones desde el FIFA, fuera.
_UEFA_NO_ELO_LEAGUES = {"NL"}


def _uefa_results_due() -> bool:
    """True si toca pedir resultados UEFA (última lectura buena hace > intervalo)."""
    try:
        from shared.firestore_client import col
        snap = col("api_meta").document(_UEFA_RESULTS_META_DOC).get()
        last = (snap.to_dict() or {}).get("fetched_at") if snap.exists else None
        if last is None:
            return True
        if isinstance(last, str):
            last = datetime.fromisoformat(last.replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - last >= _UEFA_RESULTS_MIN_INTERVAL
    except Exception:
        # Sin poder leer la marca: pedir (4 requests) antes que volver a quedarnos a ciegas.
        logger.warning("collect.uefa: no se pudo leer la marca de resultados — se piden", exc_info=True)
        return True


def _mark_uefa_results_fetched() -> None:
    try:
        from shared.firestore_client import col
        col("api_meta").document(_UEFA_RESULTS_META_DOC).set(
            {"fetched_at": datetime.now(timezone.utc)}, merge=True,
        )
    except Exception:
        logger.warning("collect.uefa: no se pudo guardar la marca de resultados", exc_info=True)

# Solo se ingieren partidos UEFA que arrancan dentro de esta ventana. La fase de liga de
# CL/EL/ECL tiene 8 jornadas repartidas de septiembre a enero y Sofascore las sirve TODAS
# de golpe; las rondas sin horario confirmado caían con la fecha de la J1 (48 partidos el
# 08-sep) y entraban en la ventana de enrich/analyze meses antes de tiempo. Con el tope,
# las jornadas lejanas se descartan y vuelven a entrar cuando de verdad están cerca.
_UEFA_FIXTURE_HORIZON_DAYS = int(os.environ.get("UEFA_FIXTURE_HORIZON_DAYS", "30"))


_UEFA_IDENTITY_DOC = "uefa_identity_map"           # api_meta/{doc}
_UEFA_IDENTITY_MAX_AGE = timedelta(days=3)
_UEFA_IDENTITY_MAX_JSON = 900_000                    # bajo el 1 MiB de un documento


def _uefa_identity_map() -> dict[str, str]:
    """{nombre normalizado → team_id} de los equipos de fútbol de team_stats, para collect.uefa.
    Se guarda en api_meta/uefa_identity_map con el número de documentos de team_stats (consulta de
    recuento, ~1 lectura por 1.000 docs) y se reutiliza mientras ese número no cambie y tenga menos de
    _UEFA_IDENTITY_MAX_AGE: un equipo nuevo o borrado cambia el número y obliga a reconstruirlo leyendo
    team_stats entera, como antes. 13-dic, cuota gratis de Firestore: antes ~3.700 lecturas por collect."""
    import json
    from collectors.team_identity import build_identity_map
    from shared.firestore_client import col, iter_all

    now = datetime.now(timezone.utc)
    n_docs = None
    try:
        n_docs = int(col("team_stats").count().get()[0][0].value)
        snap = col("api_meta").document(_UEFA_IDENTITY_DOC).get()
        saved = snap.to_dict() if snap.exists else None
        if (saved and saved.get("n_docs") == n_docs
                and now - datetime.fromisoformat(saved["built_at"]) < _UEFA_IDENTITY_MAX_AGE):
            identity = json.loads(saved["map_json"])
            logger.info("collect.uefa: mapa de identidad guardado (%d nombres, team_stats=%d docs)",
                        len(identity), n_docs)
            return identity
    except Exception:
        logger.warning("collect.uefa: mapa de identidad guardado no disponible; se reconstruye", exc_info=True)

    team_docs = [d.to_dict() or {} for d in iter_all("team_stats")]
    identity = build_identity_map(
        [t for t in team_docs if (t.get("sport") or "football").lower() == "football"]
    )
    if n_docs is not None:
        blob = json.dumps(identity, ensure_ascii=False, sort_keys=True)
        if len(blob.encode("utf-8")) <= _UEFA_IDENTITY_MAX_JSON:
            try:
                col("api_meta").document(_UEFA_IDENTITY_DOC).set(
                    {"n_docs": n_docs, "built_at": now.isoformat(), "map_json": blob})
            except Exception:
                logger.warning("collect.uefa: no se pudo guardar el mapa de identidad", exc_info=True)
    return identity


async def _collect_uefa() -> None:
    """
    Fixtures y resultados de CL/EL/ECL y Nations League (NL) desde allsportsapi2 (espejo
    de Sofascore). NL: football-data free no la cubre; sus resultados no tocan el ELO
    (ver _UEFA_NO_ELO_LEAGUES).

    football-data.org en plan free devuelve CL con 0 partidos (las previas y el playoff no
    entran), EL 403 y ECL 404, así que sin esto no entra ni un partido europeo en
    upcoming_matches por mucho que odds-api.io tenga sus cuotas.

    Regla de propiedad frente a football-data (BIDIRECCIONAL): si el partido ya está en
    upcoming_matches por otra vía (desde septiembre football-data sí sirve la fase de liga
    de CL), gana esa otra vía. La comparación es por DOS huellas — ids canónicos y nombres
    normalizados — porque cada fuente resuelve el club a un id distinto ("Como" sf_2704 vs
    "Como 1907" 7397) y la de ids sola no casaba. El doc `*_SF_*` que pierde no solo no se
    escribe: se BORRA en la pasada de poda de abajo.

    Poda: al final se eliminan los docs `allsports_uefa` SCHEDULED/TIMED de las ligas que
    SÍ se han podido leer y que no aparecen en el fetch de esta pasada — jornadas lejanas
    ya fuera de ventana, partidos ya jugados y los cedidos a football-data.

    Los clubes sin histórico sembrado no llegarán a emitir señal (DIAG_POISSON_GUARD los
    corta por falta de datos): es lo esperado hasta que la siembra los cubra.

    Cuota: ~8 requests por ciclo para fixtures (4 torneos); los resultados solo cuando han
    pasado _UEFA_RESULTS_MIN_INTERVAL desde la última lectura buena (~2 veces al día), para
    no gastar 4 veces al día lo que cambia una vez.
    """
    from collectors.allsports_uefa import UEFA_TOURNAMENTS, fetch_tournament_matches
    from collectors.team_identity import build_identity_map, match_fingerprint, resolve
    from collectors.firestore_writer import save_upcoming_matches, update_finished_matches
    from shared.firestore_client import col, get_client, iter_all

    # Mapa de identidad: nombre → id canónico de los equipos que ya existen
    # Paginado (shared.firestore_client.iter_all): team_stats tiene 2.245 docs y
    # creciendo — mismo patrón que el 504 de calculate_metrics/_alerted_poly_ids.
    try:
        identity = _uefa_identity_map()
    except Exception:
        logger.error("collect.uefa: no se pudo construir el mapa de identidad", exc_info=True)
        return

    # Regla de propiedad: qué partidos ya tiene football-data (u otra fuente no-UEFA).
    #  - huellas_id: match_fingerprint exacto (fecha + ids canónicos).
    #  - nonuefa_por_dia: {día: [(home_norm, away_norm)]} para un match blando por
    #    subcadena — "Real Betis" vs "Real Betis Balompié", "Lille" vs "Lille OSC",
    #    "Como" vs "Como 1907"… donde la huella exacta no casa.
    from collectors.team_identity import normalize as _norm_team
    huellas_id: set[str] = set()
    nonuefa_por_dia: dict[str, list[tuple[str, str]]] = {}
    try:
        # Solo los pendientes: upcoming_matches ha llegado a acumular decenas de miles de
        # docs y un stream() sin filtro es justo lo que hizo lento el analyze en su día.
        pendientes = (
            col("upcoming_matches")
            .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
            .stream()
        )
        for d in pendientes:
            m = d.to_dict() or {}
            if m.get("sport", "football") != "football" or m.get("source") == "allsports_uefa":
                continue
            fecha = str(m.get("match_date") or m.get("date") or "")
            h, a = m.get("home_team_id"), m.get("away_team_id")
            if h and a:
                huellas_id.add(match_fingerprint(fecha, h, a))
            nh, na = _norm_team(m.get("home_team", "")), _norm_team(m.get("away_team", ""))
            if fecha and nh and na:
                nonuefa_por_dia.setdefault(fecha[:10], []).append((nh, na))
    except Exception:
        logger.warning("collect.uefa: no se pudieron leer las huellas existentes", exc_info=True)

    def _mismo_equipo(x: str, y: str) -> bool:
        return bool(x) and bool(y) and (x == y or (len(x) >= 4 and x in y) or (len(y) >= 4 and y in x))

    def _lo_tiene_footballdata(fecha: str, home: str, away: str) -> bool:
        nh, na = _norm_team(home), _norm_team(away)
        if not (nh and na):
            return False
        for (fh, fa) in nonuefa_por_dia.get(str(fecha)[:10], []):
            if _mismo_equipo(nh, fh) and _mismo_equipo(na, fa):
                return True
        return False

    pedir_resultados = _uefa_results_due()
    horizonte = datetime.now(timezone.utc) + timedelta(days=_UEFA_FIXTURE_HORIZON_DAYS)
    proximos: list[dict] = []
    jugados: list[dict] = []
    ligas_leidas: set[str] = set()   # solo se poda lo que se ha podido releer
    ligas_con_resultados: set[str] = set()
    for league in UEFA_TOURNAMENTS:
        try:
            got = await fetch_tournament_matches(league, "next")
            if got:
                ligas_leidas.add(league)
            proximos += got
            if pedir_resultados:
                fin = await fetch_tournament_matches(league, "last")
                if fin:
                    ligas_con_resultados.add(league)
                jugados += fin
        except Exception:
            logger.error("collect.uefa: error recogiendo %s", league, exc_info=True)
    if pedir_resultados:
        logger.info(
            "collect.uefa: resultados pedidos — %d partidos jugados de %s",
            len(jugados), sorted(ligas_con_resultados) or "ninguna liga",
        )
        # Solo se marca si alguna liga respondió: con 429/red caída se reintenta al
        # siguiente ciclo en vez de esperar otras 10 h a ciegas.
        if ligas_con_resultados:
            _mark_uefa_results_fetched()

    def _canonizar(m: dict) -> dict:
        h = resolve(m["home_team"], m["home_source_id"], identity)
        a = resolve(m["away_team"], m["away_source_id"], identity)
        return {**m,
                "home_team_id": int(h) if str(h).isdigit() else h,
                "away_team_id": int(a) if str(a).isdigit() else a}

    def _fecha_dt(s: str) -> datetime | None:
        try:
            return datetime.fromisoformat(str(s).replace("Z", "+00:00").replace(" ", "T")[:19])
        except Exception:
            return None

    # --- Fixtures ---
    nuevos, duplicados, fuera_ventana = [], 0, 0
    vistos_por_liga: dict[str, set[str]] = {lg: set() for lg in UEFA_TOURNAMENTS}
    for m in (_canonizar(x) for x in proximos):
        fecha = m.get("match_date", "") or m.get("date", "")
        dt = _fecha_dt(fecha)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt > horizonte:
                fuera_ventana += 1
                continue
        fp_id = match_fingerprint(fecha, m["home_team_id"], m["away_team_id"])
        if fp_id in huellas_id or _lo_tiene_footballdata(
            fecha, m.get("home_team", ""), m.get("away_team", "")
        ):
            duplicados += 1
            continue   # lo tiene football-data → cedido; el doc *_SF_* se poda abajo
        huellas_id.add(fp_id)
        nonuefa_por_dia.setdefault(str(fecha)[:10], []).append(
            (_norm_team(m.get("home_team", "")), _norm_team(m.get("away_team", "")))
        )
        vistos_por_liga.get(m.get("league", ""), set()).add(m["match_id"])
        nuevos.append(m)

    if nuevos:
        await save_upcoming_matches(nuevos)

    # --- Poda: docs allsports_uefa SCHEDULED/TIMED que ya no tocan ---
    # De las ligas que SÍ se han leído esta pasada, borrar todo doc *_SF_* pendiente que
    # no esté entre los vistos: jornadas fuera de ventana (con fecha vieja de la J1),
    # partidos ya jugados y los cedidos a football-data.
    podados = 0
    if ligas_leidas:
        try:
            vivos = set()
            for lg in ligas_leidas:
                vivos |= vistos_por_liga.get(lg, set())
            a_borrar = []
            # Filtro por un solo campo (source) — siempre indexado; el status y la liga
            # se filtran en memoria (los docs allsports_uefa son unos cientos).
            uefa_pend = (
                col("upcoming_matches")
                .where(filter=FieldFilter("source", "==", "allsports_uefa"))
                .stream()
            )
            for d in uefa_pend:
                data = d.to_dict() or {}
                if data.get("status") not in ("SCHEDULED", "TIMED"):
                    continue
                if data.get("league") not in ligas_leidas:
                    continue
                if str(data.get("match_id", "")) not in vivos:
                    a_borrar.append(d.reference)
            client = get_client()
            for i in range(0, len(a_borrar), _FIRESTORE_BATCH_SIZE):
                batch = client.batch()
                for ref in a_borrar[i:i + _FIRESTORE_BATCH_SIZE]:
                    batch.delete(ref)
                batch.commit()
                podados += len(a_borrar[i:i + _FIRESTORE_BATCH_SIZE])
            # Señales huérfanas de los docs podados (incluye mercados alternativos con
            # sufijo, p.ej. CL_SF_x_btts): el partido ganador de football-data genera las
            # suyas bajo su propio match_id.
            preds_borradas = 0
            for ref in a_borrar:
                base = ref.id
                try:
                    orphans = list(
                        col("predictions")
                        .where(filter=FieldFilter("match_id", ">=", base))
                        .where(filter=FieldFilter("match_id", "<", base + _PREFIX_HI))
                        .stream()
                    )
                    for o in orphans:
                        o.reference.delete()
                        preds_borradas += 1
                except Exception:
                    logger.debug("collect.uefa: no se pudieron limpiar señales de %s", base)
            if preds_borradas:
                logger.info("collect.uefa: %d señales huérfanas eliminadas de docs podados", preds_borradas)
        except Exception:
            logger.warning("collect.uefa: error en la poda de docs allsports_uefa", exc_info=True)

    logger.info(
        "collect.uefa: %d guardados · %d cedidos a football-data · %d fuera de ventana (>%dd) "
        "· %d docs *_SF_* podados",
        len(nuevos), duplicados, fuera_ventana, _UEFA_FIXTURE_HORIZON_DAYS, podados,
    )

    # --- Resultados: match_results (graduación) + ELO ---
    if not jugados:
        return
    terminados = [_canonizar(m) for m in jugados
                  if m.get("goals_home") is not None and m.get("goals_away") is not None]
    # Regla de propiedad también en resultados de CL: no reescribir lo que ya trajo
    # football-data, salvo que una señal pendiente apunte al CL_SF_* (para graduarla).
    a_escribir, cedidos_res = terminados, []
    if any(m.get("league") == "CL" for m in terminados):
        from collectors.allsports_uefa import results_owned_by_footballdata
        try:
            fd_cl = [d.to_dict() or {} for d in
                     col("match_results").where(filter=FieldFilter("league", "==", "CL")).stream()]
            # Ids pendientes de graduar (trend_signals sin graduar, predictions sin result).
            # Las predictions de mercados alternativos llevan sufijo: CL_SF_x_btts → CL_SF_x.
            pendientes_ids: set[str] = set()
            from analyzers.trend_grader import pending_signals   # copia incremental (30-dic)
            for sig in pending_signals().values():
                pendientes_ids.add(str(sig.get("match_id", "")))
            for d in col("predictions").where(filter=FieldFilter("result", "==", None)).stream():
                mid = str((d.to_dict() or {}).get("match_id", ""))
                pendientes_ids.add(mid)
                if "_SF_" in mid:
                    pendientes_ids.add("_".join(mid.split("_")[:3]))
            a_escribir, cedidos_res = results_owned_by_footballdata(terminados, fd_cl, pendientes_ids)
        except Exception:
            logger.warning("collect.uefa: no se pudo aplicar la regla de propiedad en "
                           "resultados — se escriben todos", exc_info=True)
            a_escribir, cedidos_res = terminados, []
    escritos = await update_finished_matches(a_escribir)
    logger.info("collect.uefa: %d resultados escritos en match_results · %d de CL cedidos a "
                "football-data", escritos, len(cedidos_res))

    try:
        from enrichers.elo_rating import update_all_elos
        await update_all_elos(
            [{"home_team_id": m["home_team_id"], "away_team_id": m["away_team_id"],
              "result": ("HOME_WIN" if m["goals_home"] > m["goals_away"]
                         else "AWAY_WIN" if m["goals_away"] > m["goals_home"] else "DRAW"),
              "date": m.get("date", "")} for m in terminados
             if m.get("league") not in _UEFA_NO_ELO_LEAGUES],
            source="collect_uefa",
        )
    except Exception:
        logger.error("collect.uefa: error actualizando ELO", exc_info=True)


async def _collect_standings() -> None:
    """
    Recolecta clasificaciones de ligas domésticas (PL, PD, BL1, SA, FL1) via football-data.org.
    Escribe standings/{league_code} en Firestore con flags motivacionales para MOTIVATION_CHECK.
    Solo ligas domésticas con ≥8 equipos — skip silencioso para CL/EL/WC (torneos sin tabla).
    TTL implícito: corre junto con el collect cada 6h.
    """
    from collectors.football_api import get_standings
    from collectors.firestore_writer import save_standings
    from shared.config import SUPPORTED_FOOTBALL_LEAGUES

    # Solo ligas domésticas — CL/EL/ECL/WC no tienen standings de liga clásicos
    domestic_leagues = {k: v for k, v in SUPPORTED_FOOTBALL_LEAGUES.items()
                        if k not in ("CL", "EL", "ECL", "EC", "WC")}

    logger.info("collect.standings: %d ligas domésticas", len(domestic_leagues))
    for league_code, league_id in domestic_leagues.items():
        try:
            raw = await get_standings(league_id)
            if raw:
                await save_standings(league_code, raw)
            else:
                logger.warning("collect.standings: sin datos para %s (id=%d)", league_code, league_id)
        except Exception:
            logger.error("collect.standings: error en %s", league_code, exc_info=True)

    logger.info("collect.standings: completado")


async def _collect_allsports_football() -> None:
    """Recolecta fútbol de selecciones y sudamérica via AllSportsApi."""
    try:
        from collectors.allsports_client import get_upcoming_matches
        from collectors.firestore_writer import save_upcoming_matches

        if not os.environ.get("FOOTBALL_RAPID_API_KEY"):
            logger.warning("collect.allsports: FOOTBALL_RAPID_API_KEY no configurada")
            return

        matches = await get_upcoming_matches(days=7)
        if matches:
            await save_upcoming_matches(matches)
            logger.info("collect.allsports: %d partidos guardados", len(matches))
        else:
            logger.info("collect.allsports: sin partidos próximos")
    except Exception:
        logger.error("collect.allsports: error no controlado", exc_info=True)


async def _collect_tennis() -> None:
    """Recolecta partidos de tenis ATP/WTA via Tennis API."""
    try:
        from collectors.tennis_collector import collect_tennis_matches
        from collectors.firestore_writer import save_upcoming_matches

        matches = await collect_tennis_matches(days=7)
        if matches:
            await save_upcoming_matches(matches)
            logger.info("collect.tennis: %d partidos guardados", len(matches))
        else:
            logger.info("collect.tennis: sin torneos activos o sin partidos")
    except Exception:
        logger.error("collect.tennis: error no controlado", exc_info=True)


async def _collect_other_sports() -> None:
    """
    Recolecta partidos de hoy para NBA, NFL, MLB, NHL, MMA via API-Sports.
    Solo los partidos de hoy — conserva el budget de 100 req/dia.
    API_SPORTS_DELAY=2.0s ya integrado en cada llamada HTTP.
    """
    from collectors.api_sports_client import get_games_today, get_team_stats_bdl
    from collectors.firestore_writer import save_upcoming_matches, save_team_stats
    from shared.config import SUPPORTED_SPORTS_APISPORTS

    if not os.environ.get("FOOTBALL_RAPID_API_KEY"):
        logger.warning("collect.other_sports: FOOTBALL_RAPID_API_KEY no configurada — omitiendo")
        return

    total_games = 0
    total_teams = 0

    # NBA se recoge via ESPN en _collect_basketball_enhanced — saltar aquí para evitar 403
    _SKIP_IN_OTHER = {"nba", "basketball"}

    for sport_type, sport_name in SUPPORTED_SPORTS_APISPORTS.items():
        if sport_name.lower() in _SKIP_IN_OTHER:
            logger.debug("collect.other_sports: %s omitido (manejado por basketball_enhanced via ESPN)", sport_name)
            continue
        try:
            logger.info("collect.other_sports: obteniendo partidos de %s", sport_name.upper())
            games = await get_games_today(sport_name)

            if not games:
                logger.info("collect.other_sports: sin partidos hoy para %s", sport_name.upper())
                continue

            await save_upcoming_matches(games)
            total_games += len(games)

            # Stats de equipos que juegan hoy (max 2 partidos para conservar budget)
            team_ids_seen: set[int] = set()
            for game in games[:2]:  # limite conservador: 2 partidos por deporte
                home_id = game.get("home_team_id")
                away_id = game.get("away_team_id")

                for team_id in [home_id, away_id]:
                    if team_id and team_id not in team_ids_seen:
                        try:
                            raw_stats = await get_team_stats_bdl(sport_name, team_id)
                            await save_team_stats(team_id, raw_stats)
                            team_ids_seen.add(team_id)
                            total_teams += 1
                        except Exception:
                            logger.error(
                                "collect.other_sports: error stats %s equipo %d",
                                sport_name, team_id, exc_info=True,
                            )

        except Exception:
            logger.error(
                "collect.other_sports: error procesando %s", sport_name, exc_info=True
            )

    logger.info(
        "collect.other_sports: %d partidos, %d equipos procesados", total_games, total_teams
    )


async def _collect_basketball_enhanced() -> None:
    """Recopila partidos NBA/Euroleague y guarda team_stats enriquecido."""
    try:
        from collectors.basketball_collector import collect_basketball_games, collect_basketball_team_stats
        from collectors.firestore_writer import save_upcoming_matches

        games = await collect_basketball_games()
        if games:
            await save_upcoming_matches(games)
            await collect_basketball_team_stats(games)
            logger.info("collect.basketball_enhanced: %d partidos procesados", len(games))
        else:
            logger.info("collect.basketball_enhanced: sin partidos hoy")
    except Exception:
        logger.error("collect.basketball_enhanced: error no controlado", exc_info=True)


async def _bg_enrich() -> None:
    """
    Pipeline de enriquecimiento:
    Lee upcoming_matches SCHEDULED → aplica Poisson+ELO (futbol) o Groq (otros deportes)
    → escribe enriched_matches en Firestore.
    """
    try:
        # Aviso si collect no se ha ejecutado en esta sesion (no bloquea)
        if _status["last_collect"] is None:
            logger.warning(
                "enrich: last_collect es None — "
                "puede que los datos no sean frescos; continuando igualmente"
            )

        start = datetime.now(timezone.utc)
        logger.info("enrich: iniciando pipeline")

        from enrichers.data_enricher import run_enrichment
        count = await run_enrichment()

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        _status["last_enrich"] = datetime.now(timezone.utc).isoformat()
        logger.info("enrich: %d partidos enriquecidos en %.1fs", count, elapsed)

    except Exception as e:
        logger.error("enrich: error no controlado — %s", e, exc_info=True)


def _dedup_signals_for_match(base_match_id: str, signals: list[dict]) -> None:
    """
    Mantiene máximo 2 señales por partido: mejor 1X2 + mejor mercado alternativo.
    Las señales ya están guardadas en Firestore; borra las extras.
    """
    if len(signals) <= 2:
        return

    h2h_signals = [s for s in signals if s.get("market_type") in ("h2h", None, "")]
    alt_signals  = [s for s in signals if s.get("market_type") not in ("h2h", None, "")]

    to_delete: list[str] = []

    if len(h2h_signals) > 1:
        h2h_signals.sort(key=lambda s: float(s.get("ev", s.get("edge", 0))), reverse=True)
        to_delete += [s.get("match_id", "") for s in h2h_signals[1:]]

    if len(alt_signals) > 1:
        alt_signals.sort(key=lambda s: float(s.get("ev", s.get("edge", 0))), reverse=True)
        to_delete += [s.get("match_id", "") for s in alt_signals[1:]]

    for doc_id in to_delete:
        if not doc_id:
            continue
        try:
            from shared.firestore_client import col
            col("predictions").document(doc_id).delete()
            logger.debug("dedup: eliminada señal extra %s de %s", doc_id, base_match_id)
        except Exception as e:
            logger.warning("dedup: error eliminando %s — %s", doc_id, e)

    if to_delete:
        logger.info("dedup(%s): %d señales eliminadas, quedan 2 máx", base_match_id, len(to_delete))


def _dedup_signals_for_fixture(fixture_key: str, base_match_ids: list[str]) -> int:
    """
    Deduplica señales del MISMO PARTIDO FÍSICO repartidas en varios docs (match_id
    distinto por fuente): p.ej. `CL_SF_16939034` (Como @1.95) y `575339` (RB Leipzig
    @3.40) para Como–RB Leipzig. `_dedup_signals_for_match` no lo pilla porque opera
    por prefijo de un único match_id.

    Regla: por partido físico se conserva 1 señal 1X2 (la de mayor EV — esto elimina el
    lado contrario) + 1 mercado alternativo (el de mayor EV). El resto se borra de
    `predictions`. El doc que sobrevive es el de football-data cuando existe (id numérico),
    sólo para desempatar EVs idénticos. Devuelve cuántas señales se han borrado.
    """
    from shared.firestore_client import col

    if len(base_match_ids) < 2:
        return 0

    preds: list[dict] = []
    for base in base_match_ids:
        try:
            for d in (
                col("predictions")
                .where(filter=FieldFilter("match_id", ">=", base))
                .where(filter=FieldFilter("match_id", "<", base + _PREFIX_HI))
                .stream()
            ):
                rec = d.to_dict() or {}
                rec["_id"] = d.id
                preds.append(rec)
        except Exception as e:
            logger.debug("dedup_fixture: error leyendo predictions de %s — %s", base, e)

    if len(preds) < 2:
        return 0

    def _ev(s: dict) -> float:
        try:
            return float(s.get("ev", s.get("edge", 0)) or 0)
        except (TypeError, ValueError):
            return 0.0

    # football-data (id numérico) gana los empates de EV
    def _rank(s: dict) -> tuple:
        return (_ev(s), 0 if str(s.get("match_id", "")).split("_")[0].isdigit() else -1)

    h2h = [s for s in preds if s.get("market_type") in ("h2h", None, "")]
    alt = [s for s in preds if s.get("market_type") not in ("h2h", None, "")]

    to_delete: list[str] = []
    if len(h2h) > 1:
        h2h.sort(key=_rank, reverse=True)
        to_delete += [s["_id"] for s in h2h[1:]]
    # alternativos: 1 por tipo de mercado (totals/btts/ah…), el de mayor EV
    by_mkt: dict[str, list[dict]] = {}
    for s in alt:
        by_mkt.setdefault(s.get("market_type", "?"), []).append(s)
    for mkt, group in by_mkt.items():
        if len(group) > 1:
            group.sort(key=_rank, reverse=True)
            to_delete += [s["_id"] for s in group[1:]]

    deleted = 0
    for doc_id in to_delete:
        try:
            col("predictions").document(doc_id).delete()
            deleted += 1
        except Exception as e:
            logger.warning("dedup_fixture: error eliminando %s — %s", doc_id, e)
    if deleted:
        logger.info(
            "dedup_fixture(%s): %d señales duplicadas eliminadas (%s)",
            fixture_key, deleted, "+".join(base_match_ids),
        )
    return deleted


async def _bg_analyze() -> None:
    """
    Pipeline de analisis:
    Lee enriched_matches SCHEDULED → genera senales de value bet → escribe predictions.
    Con la caché de la pasada (analyzers/analyze_pass_cache, 18-dic, cuota gratis de Firestore):
    upcoming_matches se lee una vez, los documentos por id repetidos una vez y team_corner_stats por
    la copia incremental.
    """
    from analyzers import analyze_pass_cache as _apc
    _token = _apc.begin()
    try:
        await _bg_analyze_pass()
    finally:
        _apc.end(_token)


async def _bg_analyze_pass() -> None:
    try:
        if _status["last_enrich"] is None:
            logger.warning(
                "analyze: last_enrich es None — "
                "puede que los datos no sean frescos; continuando igualmente"
            )

        start = datetime.now(timezone.utc)
        logger.info("analyze: iniciando pipeline")

        from analyzers.value_bet_engine import generate_signal
        from shared.firestore_client import col

        # Leer enriched_matches usando db.get_all() para SOLO los IDs que necesitamos.
        # ANTES: list(col("enriched_matches").stream()) leía 5000+ docs históricos → lento.
        # AHORA: db.get_all(refs) = 1 RPC con los N IDs del día → N × 1ms en vez de 5000 × Xms.
        try:
            from datetime import timedelta as _td
            from shared.firestore_client import get_client as _get_fs_client2
            from shared.config import COLLECTION_PREFIX as _COL_PFX

            _now_utc = datetime.now(timezone.utc)
            _cutoff_24h = (_now_utc + _td(days=7)).isoformat()
            _today_str = _now_utc.date().isoformat()
            _fs = _get_fs_client2()

            upcoming_docs_raw = list(
                col("upcoming_matches")
                    .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
                    .stream()
            )
            # La única lectura de upcoming_matches de la pasada: de aquí salen también la guarda de
            # cuotas por liga y los torneos de tenis del pre-fetch (analyze_pass_cache).
            from analyzers.analyze_pass_cache import current as _apc_current
            if _apc_current() is not None:
                _apc_current().set_upcoming(upcoming_docs_raw)
            # Solo IDs de partidos en las próximas 24h
            upcoming_ids_48h: set[str] = set()
            for d in upcoming_docs_raw:
                data = d.to_dict()
                mid = str(data.get("match_id", ""))
                if not mid:
                    continue
                md = data.get("match_date") or data.get("date")
                if md is None:
                    upcoming_ids_48h.add(mid)
                    continue
                if isinstance(md, str):
                    md_str = md[:10]
                elif hasattr(md, "date"):
                    md_str = md.date().isoformat()
                else:
                    md_str = str(md)[:10]
                if _today_str <= md_str <= _cutoff_24h[:10]:
                    upcoming_ids_48h.add(mid)

            # db.get_all(): 1 sola RPC para N documentos específicos (sin leer toda la colección)
            enriched_refs = [
                _fs.collection(f"{_COL_PFX}enriched_matches").document(mid)
                for mid in upcoming_ids_48h
            ]
            docs_raw = list(_fs.get_all(enriched_refs)) if enriched_refs else []
            docs = [d for d in docs_raw if d.exists]
            logger.info(
                "analyze: %d enriched (7d) de %d upcoming SCHEDULED (get_all %d refs)",
                len(docs), len(upcoming_ids_48h), len(enriched_refs),
            )
        except Exception:
            logger.error("analyze: error leyendo enriched_matches", exc_info=True)
            return

        weights_version = 0
        try:
            from analyzers.value_bet_engine import _get_weights_version
            weights_version = _get_weights_version()
        except Exception:
            pass

        signals_generated = 0

        # --- Pre-fetch odds en paralelo (cubre TODAS las fuentes HTTP) ---
        # Sin esto: N ligas × 15s secuencial → timeout. Con esto: ~15s en paralelo.
        try:
            from analyzers.value_bet_engine import _ODDS_SPORT_MAP, _get_league_events
            from analyzers.football_markets import _fetch_oddspapi_league, _ODDSPAPI_LEAGUE_MAP as _OP_MAP
            from analyzers.basketball_analyzer import _fetch_basketball_odds
            from analyzers.tennis_analyzer import _fetch_tennis_odds, _TENNIS_SPORT_KEYS
            from analyzers.corners_bookings import _fetch_fixtures_for_date
            from datetime import date as _date_pf

            _now = datetime.now(timezone.utc)
            _today = _date_pf.today()
            _active_leagues = {d.to_dict().get("league", "") for d in docs}
            # Solo ligas de fútbol con mapeado en OddsPapi (las demás harían un request sin filtro)
            _active_football_leagues = _active_leagues & set(_OP_MAP.keys())

            # Torneos de tenis con partidos programados
            try:
                # De la lectura de upcoming_matches de la pasada (mismo filtro y tope que la consulta
                # de antes: sport == tennis, SCHEDULED/TIMED, 100 por orden de id).
                from analyzers.analyze_pass_cache import current as _apc_cur, TENNIS_PREFETCH_LIMIT
                _pc_t = _apc_cur()
                if _pc_t is not None and _pc_t.upcoming is not None:
                    _tennis_rows = _pc_t.upcoming_docs(sport="tennis")[:TENNIS_PREFETCH_LIMIT]
                else:
                    _tennis_rows = [d.to_dict() for d in (
                        col("upcoming_matches")
                        .where(filter=FieldFilter("sport", "==", "tennis"))
                        .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
                        .limit(TENNIS_PREFETCH_LIMIT)
                        .stream()
                    )]
                _tennis_sks = {
                    _TENNIS_SPORT_KEYS.get(
                        d.get("tournament", "") or d.get("league", "")
                    )
                    for d in _tennis_rows
                } - {None}
            except Exception:
                _tennis_sks = set()

            from datetime import timedelta as _td_pf
            _week_end = _today + _td_pf(days=7)

            # Pre-fetch odds-api.io (primaria): una coroutine por liga activa
            from shared.config import ODDSAPIIO_KEY as _ODDSAPIIO_KEY
            _oaio_coros = []
            if _ODDSAPIIO_KEY:
                from collectors.odds_apiio_client import get_league_odds as _get_oaio_odds
                _oaio_coros = [_get_oaio_odds(lg) for lg in _active_leagues if lg]

            # Baloncesto: The Odds API cobra 3 créditos por liga (h2h+spreads+totals) aunque no
            # haya partidos — en pretemporada NBA eran ~6 créditos/día tirados. Solo se pide la
            # liga que tenga algún partido en la misma ventana que analiza este run.
            _BBALL_SPORT_KEYS = {"NBA": "basketball_nba", "NBA_GL": "basketball_nba",
                                 "EUROLEAGUE": "basketball_euroleague"}
            _bball_sks: set[str] = set()
            for _d in upcoming_docs_raw:
                _bd = _d.to_dict() or {}
                if (_bd.get("sport") in ("nba", "basketball")
                        and str(_bd.get("match_id", "")) in upcoming_ids_48h
                        and _bd.get("league") in _BBALL_SPORT_KEYS):
                    _bball_sks.add(_BBALL_SPORT_KEYS[_bd["league"]])
            logger.info("analyze: pre-fetch baloncesto The Odds API → %s",
                        sorted(_bball_sks) or "ninguna liga con partidos")

            from analyzers.value_bet_engine import _has_upcoming_matches_for_league as _has_upcoming
            _prefetch_coros = (
                # odds-api.io: fuente primaria — pre-fetch todas las ligas activas
                _oaio_coros
                # The Odds API: secundaria — solo ligas con partidos en próximas 48h.
                # Sin baloncesto: el motor de valor no analiza basket (lo hace
                # basketball_analyzer con su propia petición h2h+spreads+totals, abajo);
                # pedirlo aquí también gastaba 1 crédito más por liga y día (NBA + Euroliga).
                + [_get_league_events(sk, "prefetch", _now)
                   for lg, sk in _ODDS_SPORT_MAP.items()
                   if lg in _active_leagues and not sk.startswith("basketball_")
                   and _has_upcoming(lg, 48)]
                # OddsPapi v4: un único rango semanal [hoy, hoy+7d]. La llamada extra
                # a "solo hoy" era redundante — el rango semanal ya lo cubre y ahora
                # _fetch_fixtures_for_date reutiliza cualquier rango que contenga el
                # pedido, así que las búsquedas por partido salen de esta misma carga.
                + [_fetch_fixtures_for_date(_today, to_date=_week_end)]
                # The Odds API: baloncesto (NBA + Euroleague), solo ligas con partidos
                # ACB excluido: basketball_spain_acb no existe en The Odds API (HTTP 404)
                + [_fetch_basketball_odds(sk) for sk in sorted(_bball_sks)]
                # The Odds API: torneos de tenis activos
                + [_fetch_tennis_odds(sk, "prefetch") for sk in _tennis_sks]
            )
            logger.info("analyze: pre-fetching %d coroutines en paralelo", len(_prefetch_coros))
            await asyncio.gather(*_prefetch_coros, return_exceptions=True)
            logger.info("analyze: pre-fetch completado — todas las fuentes en cache")
        except Exception:
            logger.warning("analyze: error en pre-fetch odds — continuando sin cache", exc_info=True)

        # --- Fútbol (via enriched_matches con Poisson) ---
        from analyzers.player_props import generate_player_props_signals
        from analyzers.corners_bookings import generate_corners_signals, save_signals
        from analyzers.value_bet_engine import _ODDS_SPORT_MAP, _FOOTBALL_SPORT_KEYS
        from datetime import date as _date

        # Diagnóstico: ligas en enriched_matches vs. ligas con cobertura de señales extra
        _leagues_all    = {d.to_dict().get("league", "?") for d in docs}
        _leagues_extra  = {lg for lg in _leagues_all if _ODDS_SPORT_MAP.get(lg, "") in _FOOTBALL_SPORT_KEYS}
        _leagues_skip   = _leagues_all - _leagues_extra
        logger.info(
            "analyze: ligas en enriched=%s | con señales extra=%s | sin cobertura=%s",
            sorted(_leagues_all), sorted(_leagues_extra), sorted(_leagues_skip),
        )

        from shared.match_timing import signal_is_too_late, kickoff_label
        from collectors.team_identity import physical_fixture_key
        _skipped_started = 0

        # Partido físico (fecha+equipos normalizados) → match_ids distintos que lo cubren.
        # Al final del bucle se deduplican las señales entre esos docs (lados contrarios,
        # tope por partido) — ver _dedup_signals_for_fixture.
        _fixtures_this_run: dict[str, set[str]] = {}

        for doc in docs:
            enriched = doc.to_dict()
            # TIMING_GUARD: no analizar partidos ya empezados o demasiado próximos al
            # inicio (status puede seguir SCHEDULED si el collect no se ha refrescado).
            if signal_is_too_late(enriched.get("match_date") or enriched.get("date")):
                _skipped_started += 1
                logger.info(
                    "analyze: TIMING_GUARD descarta %s (%s vs %s) — inicio %s ya pasado/demasiado próximo",
                    enriched.get("match_id"), enriched.get("home_team"), enriched.get("away_team"),
                    kickoff_label(enriched.get("match_date") or enriched.get("date")),
                )
                continue
            # FIX1: generate_signal y mercados auxiliares son exclusivos de fútbol.
            # NBA/basketball pasan por generate_basketball_signals() — procesarlos aquí
            # también causaba doble-análisis con ensemble inflado (Timberwolves EV+106%).
            _doc_sport = enriched.get("sport", "football")
            if _doc_sport not in ("football", "soccer", ""):
                logger.info(
                    "analyze: sport=%s — skipping generate_signal loop (no es fútbol) [%s]",
                    _doc_sport, enriched.get("match_id"),
                )
                continue
            try:
                signals = await generate_signal(enriched)
                signals_generated += len(signals)
                # Deduplicar: incluye también señales de football_markets (btts, ah, etc.)
                # que generate_signal guarda internamente sin retornarlas.
                base_match_id = str(enriched.get("match_id", ""))
                if base_match_id:
                    _fx_key = physical_fixture_key(
                        enriched.get("match_date") or enriched.get("date"),
                        enriched.get("home_team", ""), enriched.get("away_team", ""),
                    )
                    if _fx_key:
                        _fixtures_this_run.setdefault(_fx_key, set()).add(base_match_id)
                    try:
                        from shared.firestore_client import col as _col_dedup
                        all_match_docs = list(
                            _col_dedup("predictions")
                            .where(filter=FieldFilter("match_id", ">=", base_match_id))
                            .where(filter=FieldFilter("match_id", "<=", base_match_id + ""))
                            .stream()
                        )
                        all_signal_dicts = [d.to_dict() for d in all_match_docs if d.to_dict()]
                        _dedup_signals_for_match(base_match_id, all_signal_dicts)
                    except Exception as _dedup_e:
                        logger.debug("dedup: error leyendo predictions para %s — %s", base_match_id, _dedup_e)
            except Exception:
                logger.error(
                    "analyze: error en generate_signal para %s",
                    enriched.get("match_id"), exc_info=True,
                )

            # Player props (goleador + asistente)
            try:
                prop_sigs = await generate_player_props_signals(enriched, weights_version)
                signals_generated += len(prop_sigs)
            except Exception:
                logger.error("analyze: error player_props %s", enriched.get("match_id"), exc_info=True)

            # Corners + bookings 1X2
            try:
                match_date_raw = enriched.get("match_date")
                if hasattr(match_date_raw, "date"):
                    match_date_d = match_date_raw.date()
                elif isinstance(match_date_raw, str):
                    from datetime import date as _date2
                    match_date_d = _date2.fromisoformat(match_date_raw[:10])
                else:
                    match_date_d = _date.today()
                cb_sigs = await generate_corners_signals(
                    home_team  = enriched.get("home_team", ""),
                    away_team  = enriched.get("away_team", ""),
                    league     = enriched.get("league", ""),
                    match_date = match_date_d,
                )
                if cb_sigs:
                    await save_signals(cb_sigs, enriched.get("match_id", ""), enriched)
                signals_generated += len(cb_sigs)
            except Exception:
                logger.error("analyze: error corners_bookings %s", enriched.get("match_id"), exc_info=True)

        # --- Dedup entre docs del MISMO partido físico ---
        # Cubre el caso de dos fuentes con match_id distinto (CL_SF_* de allsports_uefa y
        # el id numérico de football-data) que se cuelan como partidos separados y emiten
        # señales de lados contrarios (Como @1.95 / RB Leipzig @3.40).
        _fx_dups = {k: sorted(v) for k, v in _fixtures_this_run.items() if len(v) > 1}
        if _fx_dups:
            _fx_deleted = 0
            for _k, _ids in _fx_dups.items():
                try:
                    _fx_deleted += _dedup_signals_for_fixture(_k, _ids)
                except Exception:
                    logger.warning("analyze: error en dedup_fixture %s", _k, exc_info=True)
            logger.info(
                "analyze: dedup por partido físico — %d fixtures con doc duplicado, %d señales eliminadas",
                len(_fx_dups), _fx_deleted,
            )

        # --- Tenis — solo partidos en las próximas 48h ---
        try:
            from analyzers.tennis_analyzer import generate_tennis_signals
            tennis_docs = [
                d for d in upcoming_docs_raw
                if d.to_dict().get("sport") == "tennis"
                and str(d.to_dict().get("match_id", "")) in upcoming_ids_48h
            ]
            logger.info("analyze: %d partidos de tenis (48h) a analizar", len(tennis_docs))
            _tennis_sigs = 0
            _tennis_no_stats = 0
            for tdoc in tennis_docs:
                match = tdoc.to_dict()
                if signal_is_too_late(match.get("match_date") or match.get("date")):
                    _skipped_started += 1
                    logger.info(
                        "analyze: TIMING_GUARD descarta tenis %s — inicio %s ya pasado/demasiado próximo",
                        match.get("match_id"), kickoff_label(match.get("match_date") or match.get("date")),
                    )
                    continue
                try:
                    sigs = await generate_tennis_signals(match, weights_version)
                    if sigs:
                        _tennis_sigs += len(sigs)
                    else:
                        _tennis_no_stats += 1
                except Exception:
                    logger.error("analyze: error tennis %s", match.get("match_id"), exc_info=True)
            logger.info(
                "analyze: tenis — %d señales, %d sin stats (RapidAPI host roto: necesita api-tennis.p.rapidapi.com)",
                _tennis_sigs, _tennis_no_stats,
            ) if _tennis_no_stats else logger.info("analyze: tenis — %d señales generadas", _tennis_sigs)
        except Exception:
            logger.error("analyze: error cargando tennis_analyzer", exc_info=True)

        # --- Baloncesto — solo partidos en las próximas 48h ---
        try:
            from analyzers.basketball_analyzer import generate_basketball_signals
            bball_docs = [
                d for d in upcoming_docs_raw
                if d.to_dict().get("sport") in ("nba", "basketball")
                and str(d.to_dict().get("match_id", "")) in upcoming_ids_48h
            ]
            logger.info("analyze: %d partidos de baloncesto (48h) a analizar", len(bball_docs))
            for bdoc in bball_docs:
                game = bdoc.to_dict()
                if signal_is_too_late(game.get("match_date") or game.get("date")):
                    _skipped_started += 1
                    logger.info(
                        "analyze: TIMING_GUARD descarta baloncesto %s — inicio %s ya pasado/demasiado próximo",
                        game.get("match_id"), kickoff_label(game.get("match_date") or game.get("date")),
                    )
                    continue
                try:
                    sigs = await generate_basketball_signals(game, weights_version)
                    signals_generated += len(sigs)
                    if sigs:
                        _dedup_signals_for_match(str(game.get("match_id", "")), sigs)
                except Exception:
                    logger.error("analyze: error basketball %s", game.get("match_id"), exc_info=True)
        except Exception:
            logger.error("analyze: error cargando basketball_analyzer", exc_info=True)

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        _status["last_analyze"] = datetime.now(timezone.utc).isoformat()

        # Diagnóstico odds-api.io — log al final donde Cloud Logging no dropa
        try:
            from collectors.odds_apiio_client import _EVENT_CACHE as _oaio_ev_cache, _SPORTS_CACHE as _oaio_sp_cache
            from shared.config import ODDSAPIIO_KEY as _oaio_key
            _oaio_summary = {
                lg: f"{len(e['events'])}{'(err)' if e.get('error') else ''}"
                for lg, e in _oaio_ev_cache.items()
            }
            logger.info(
                "analyze[diag]: oddsapiio key_set=%s sports_cached=%d event_cache=%s",
                bool(_oaio_key), len(_oaio_sp_cache), _oaio_summary,
            )
        except Exception as _diag_e:
            logger.warning("analyze[diag]: error leyendo oaio cache — %s", _diag_e)

        # Volcar los bloqueos de filtro acumulados durante el análisis (escritura por
        # lotes; ver value_bet_engine._flush_filter_blocks).
        try:
            from analyzers.value_bet_engine import _flush_filter_blocks
            _blocks_written = _flush_filter_blocks()
            if _blocks_written:
                logger.info("analyze: %d bloqueos de filtro registrados", _blocks_written)
        except Exception:
            logger.warning("analyze: error volcando filter_blocks", exc_info=True)

        logger.info(
            "analyze: %d senales generadas de %d enriquecidos en %.1fs "
            "(%d partidos descartados por TIMING_GUARD: ya empezados/demasiado próximos)",
            signals_generated, len(docs), elapsed, _skipped_started,
        )

        # Detector de arbitraje APAGADO (13-dic): no encontraba nada (enriched_matches no tiene status)
        # y el que sirve es /run-matched-scan. _bg_arb se queda sin llamadas.

        # Odds change check: notificar cambios de cuota >10% en predicciones pendientes
        _tg_url = os.environ.get("TELEGRAM_BOT_URL", "")
        if _tg_url and CLOUD_RUN_TOKEN:
            try:
                import httpx as _httpx_oc
                async with _httpx_oc.AsyncClient(timeout=15.0) as _hx:
                    await _hx.post(
                        f"{_tg_url}/run-odds-check",
                        headers={"x-cloud-token": CLOUD_RUN_TOKEN},
                    )
                logger.info("analyze: odds-check lanzado en telegram-bot")
            except Exception as _oce:
                logger.debug("analyze: error lanzando odds-check — %s", _oce)

    except Exception as e:
        logger.error("analyze: error no controlado — %s", e, exc_info=True)


async def _bg_learning() -> None:
    """
    Pipeline de aprendizaje diario:
    Evalua predicciones pasadas contra resultados reales → ajusta pesos del modelo.
    """
    try:
        logger.info("learning: iniciando pipeline")
        start = datetime.now(timezone.utc)

        from learner.learning_engine import run_daily_learning
        await run_daily_learning()

        # Limpiar FINISHED >48h después de que el learning haya evaluado resultados
        try:
            deleted = await _cleanup_stale_upcoming()
            if deleted:
                logger.info("learning.cleanup: %d partidos FINISHED eliminados de upcoming_matches", deleted)
        except Exception as exc:
            logger.warning("learning.cleanup: error no crítico — %s", exc)

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        logger.info("learning: completado en %.1fs", elapsed)

    except Exception as e:
        logger.error("learning: error no controlado — %s", e, exc_info=True)


async def _bg_sports_backtest() -> None:
    """
    Backtest de calidad histórico (backtest_engine.run_full_backtest).
    Llama a API-Football para 5 ligas × 3 temporadas, calcula ROI/sharpe/CLV,
    auto-calibra thresholds y guarda en Firestore backtest_results.
    Puede tardar 30-60 min — retorna 202 inmediatamente.
    """
    global _backtest_status
    _backtest_status["running"] = True
    _backtest_status["started_at"] = datetime.now(timezone.utc).isoformat()
    _backtest_status["finished_at"] = None
    _backtest_status["result"] = None
    _backtest_status["error"] = None

    try:
        logger.info("sports-backtest: iniciando backtest histórico de calidad")
        start = datetime.now(timezone.utc)

        api_key = os.environ.get("FOOTBALL_RAPID_API_KEY", "")
        from backtester.backtest_engine import run_full_backtest
        summary = await run_full_backtest(api_key=api_key)

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        logger.info("sports-backtest: completado en %.0fs — %s", elapsed, summary)
        _backtest_status["result"] = summary
        _backtest_status["finished_at"] = datetime.now(timezone.utc).isoformat()

    except Exception as e:
        logger.error("sports-backtest: error no controlado — %s", e, exc_info=True)
        _backtest_status["error"] = str(e)
        _backtest_status["finished_at"] = datetime.now(timezone.utc).isoformat()
    finally:
        _backtest_status["running"] = False


async def _bg_backtest() -> None:
    """
    Backtesting historico contra las ultimas 2 temporadas.
    Ejecutar UNA SOLA VEZ al inicializar el sistema.
    Puede tardar 30-60 min por rate limit de football-data.org.
    """
    try:
        logger.info("backtest: iniciando — esto puede tardar 30-60 min")
        start = datetime.now(timezone.utc)

        from backtester.backtest import run_backtest
        result = await run_backtest(seasons=2)

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        logger.info(
            "backtest: completado en %.0fs — accuracy=%.1f%% partidos=%d pesos=%s",
            elapsed,
            result.get("accuracy", 0) * 100,
            result.get("matches_processed", 0),
            result.get("weights_final", {}),
        )

    except Exception as e:
        logger.error("backtest: error no controlado — %s", e, exc_info=True)


async def _bg_arb() -> None:
    """
    Pipeline de detección de arbitraje:
    1. Lee enriched_matches con odds_current != None de las últimas 24h.
    2. Formatea para arbitrage_detector.detect_and_store_arbitrage.
    3. Envía alerta Telegram por cada arb encontrado.
    """
    try:
        logger.info("arb: iniciando detección de arbitraje")
        from shared.firestore_client import col
        from collectors.arbitrage_detector import detect_and_store_arbitrage, format_arb_telegram

        cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

        try:
            # Firestore no soporta != con None — filtrar por status en Python
            raw_docs = list(
                col("enriched_matches")
                .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
                .stream()
            )
        except Exception as e:
            logger.warning("arb: error leyendo enriched_matches — %s", e)
            raw_docs = []

        # Filtrar por las últimas 24h y que tengan odds_current (en Python)
        enriched_docs: list[dict] = []
        for d in raw_docs:
            data = d.to_dict()
            match_date = data.get("match_date") or data.get("updated_at") or ""
            if isinstance(match_date, str) and match_date >= cutoff_24h:
                enriched_docs.append(data)
            elif hasattr(match_date, "isoformat") and match_date.isoformat() >= cutoff_24h:
                enriched_docs.append(data)

        logger.info("arb: %d partidos enriquecidos con cuotas en las últimas 24h", len(enriched_docs))

        # Construir estructura markets para el detector
        markets: list[dict] = []
        for enriched in enriched_docs:
            odds_current = enriched.get("odds_current")
            if not odds_current or not isinstance(odds_current, dict):
                continue

            bookmakers: list[dict] = []
            # odds_current puede ser {bookmaker: {home, draw, away}} o lista
            if isinstance(odds_current, dict):
                for bm_name, bm_odds in odds_current.items():
                    if isinstance(bm_odds, dict):
                        bookmakers.append({
                            "name": bm_name,
                            "home_odds": bm_odds.get("home") or bm_odds.get("1") or 0,
                            "draw_odds": bm_odds.get("draw") or bm_odds.get("X") or 0,
                            "away_odds": bm_odds.get("away") or bm_odds.get("2") or 0,
                        })

            if not bookmakers:
                continue

            markets.append({
                "match": f"{enriched.get('home_team', '')} vs {enriched.get('away_team', '')}",
                "home": enriched.get("home_team", ""),
                "away": enriched.get("away_team", ""),
                "league": enriched.get("league", ""),
                "bookmakers": bookmakers,
            })

        arbs = await detect_and_store_arbitrage(markets)

        from collectors.arbitrage_detector import build_arb_prediction
        from shared.firestore_client import col as _col_arb
        telegram_url = os.environ.get("TELEGRAM_BOT_URL", "")
        cloud_run_token = os.environ.get("CLOUD_RUN_TOKEN", "")
        sent = 0
        for idx, arb in enumerate(arbs):
            try:
                # Guardar en predictions con market_type=ARBITRAGE
                match_id_arb = f"arb_{int(datetime.now(timezone.utc).timestamp())}_{idx}"
                pred = build_arb_prediction(arb, match_id_arb)
                try:
                    _col_arb("predictions").document(pred["match_id"]).set(pred)
                except Exception as _fe:
                    logger.warning("arb: error guardando prediction arb — %s", _fe)

                # Enviar alerta Telegram con formato 💎
                message = format_arb_telegram(arb)
                if telegram_url:
                    import httpx as _httpx
                    async with _httpx.AsyncClient(timeout=10.0) as client:
                        await client.post(
                            f"{telegram_url}/send-alert",
                            headers={"x-cloud-token": cloud_run_token},
                            json={"type": "arbitrage", "data": {"message": message, "arb": pred}},
                        )
                    sent += 1
            except Exception as e:
                logger.warning("arb: error procesando arb — %s", e)

        logger.info("arb: %d arbs encontrados, %d alertas Telegram enviadas", len(arbs), sent)

    except Exception as e:
        logger.error("arb: error no controlado — %s", e, exc_info=True)


async def _bg_fdco_collect() -> None:
    """
    Descarga stats de corners/tarjetas de football-data.co.uk para todas las ligas.
    Un CSV por liga (~300KB) — sin cuota de API, sin coste.
    """
    try:
        logger.info("fdco-collect: iniciando descarga de stats corners/tarjetas")
        from collectors.fdco_collector import run_all_leagues

        # Temporada calculada en runtime — football-data.co.uk codifica por año de FIN
        # (2024/25 → 2025). Estaba fijo en 2025: pasada una temporada, team_corner_stats
        # se habría quedado congelada en 2024/25 para siempre.
        _now = datetime.now(timezone.utc)
        season_year = _now.year + 1 if _now.month >= 7 else _now.year

        results = await run_all_leagues(season_year=season_year)
        total_teams = sum(results.values())
        logger.info(
            "fdco-collect: completado (temporada %d) — %d equipos guardados en %d ligas: %s",
            season_year, total_teams, len(results), results,
        )
    except Exception as e:
        logger.error("fdco-collect: error no controlado — %s", e, exc_info=True)


async def _bg_trend_finder() -> None:
    """Feed de tendencias estadísticas (sin cuotas/EV) → tema Telegram 'Tendencias'."""
    try:
        logger.info("trends: iniciando generación de tendencias")
        from analyzers.trend_finder import run_trend_finder

        summary = await run_trend_finder()
        logger.info("trends: completado — %s", summary)
    except Exception as e:
        logger.error("trends: error no controlado — %s", e, exc_info=True)


async def _bg_trend_grade() -> None:
    """Gradúa trend_signals pendientes (series contra match_results, rolling contra FDCO)."""
    try:
        logger.info("trend-grade: iniciando graduación de tendencias")
        from analyzers.trend_grader import run_trend_grader

        summary = await run_trend_grader()
        logger.info("trend-grade: completado — %s", summary)
    except Exception as e:
        logger.error("trend-grade: error no controlado — %s", e, exc_info=True)
