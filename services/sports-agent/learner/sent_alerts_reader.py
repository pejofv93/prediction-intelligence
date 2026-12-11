"""Lectura de alerts_sent (deportes) para el aprendizaje diario, UNA vez por pasada y solo los envíos
recientes (11-dic, Firestore a cuota gratis).

Antes, grade_sent_alerts y run_closing_clv recorrían cada uno TODO alerts_sent de deportes (~4.000
lecturas cada uno, cada día) y luego descartaban lo antiguo: el primero solo gradúa partidos de los
últimos 30 días y el segundo busca el cierre de los de los últimos 60. Ahora:
  - consulta por sent_at >= ahora − LOOKBACK_DAYS (índice de un campo, sin índice compuesto), paginada;
  - el tipo (sports_sent / sports_shadow) se filtra aquí, en Python;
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
    from google.cloud.firestore_v1.base_query import FieldFilter
    from shared.firestore_client import col
    since = now - timedelta(days=days)
    out, cursor, n_read = [], None, 0
    types = set(SPORTS_GRADED_TYPES)
    while True:
        q = col("alerts_sent").where(filter=FieldFilter("sent_at", ">=", since)).order_by("sent_at").limit(PAGE)
        if cursor is not None:
            q = q.start_after(cursor)
        page = list(q.stream())
        n_read += len(page)
        for snap in page:
            d = snap.to_dict() or {}
            if d.get("type") in types:
                out.append((snap.id, d))
        if len(page) < PAGE:
            break
        cursor = page[-1]
    logger.info("alerts_sent recientes (%d días): %d leídos, %d de deportes", days, n_read, len(out))
    _cache[days] = (time.monotonic(), out)
    return out


def clear_cache() -> None:
    _cache.clear()
