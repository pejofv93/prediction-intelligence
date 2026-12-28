"""Lectura de alerts_sent (deportes) para el aprendizaje diario, UNA vez por pasada y solo los envíos
recientes (11-dic, Firestore a cuota gratis).

Antes, grade_sent_alerts y run_closing_clv recorrían cada uno TODO alerts_sent de deportes (~4.000
lecturas cada uno, cada día) y luego descartaban lo antiguo: el primero solo gradúa partidos de los
últimos 30 días y el segundo busca el cierre de los de los últimos 60. Ahora:
  - desde el 28-dic, por la copia incremental de cada tipo (sports_sent / sports_shadow,
    shared/report_docs_cache): la copia + lo marcado con touched_at; sent_at >= ahora − LOOKBACK_DAYS
    se filtra aquí, en Python (antes la consulta por sent_at traía también todos los demás tipos);
  - el resultado se guarda CACHE_TTL en memoria para que la segunda función de la misma pasada no lea.
LOOKBACK_DAYS = 60 días de closing_clv + 15 de margen (un envío sale como mucho unos días antes del
partido). Un envío sin sent_at (no los hay desde que existe el campo) no se leería.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

from shared.config import SPORTS_GRADED_TYPES

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 75
CACHE_TTL_S = 30 * 60
PAGE = 500
_cache: dict = {}


def recent_sports_alerts(now: datetime | None = None, days: int = LOOKBACK_DAYS) -> list[tuple[str, dict]]:
    """[(id, doc)] de alerts_sent de deportes enviados en los últimos `days` días. Lanza si Firestore
    falla (cada llamador ya lo captura y lo registra)."""
    now = now or datetime.now(timezone.utc)
    hit = _cache.get(days)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    # 28-dic: por la copia incremental de cada tipo (shared/report_docs_cache): antes la consulta por
    # sent_at traía todos los tipos de alerts_sent (~1.500 lecturas para quedarse con los de deportes).
    from shared.report_docs_cache import alerts_of_type
    since = now - timedelta(days=days)
    out, n_read = [], 0
    for t in SPORTS_GRADED_TYPES:
        docs = alerts_of_type(t)
        n_read += len(docs)
        for doc_id, d in docs.items():
            sa = _as_utc(d.get("sent_at"))
            if sa is not None and sa >= since:
                out.append((doc_id, d))
    out.sort(key=lambda x: _as_utc(x[1].get("sent_at")))
    logger.info("alerts_sent recientes (%d días): %d en las copias, %d de deportes", days, n_read, len(out))
    _cache[days] = (time.monotonic(), out)
    return out


def _as_utc(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return None


def clear_cache() -> None:
    _cache.clear()
