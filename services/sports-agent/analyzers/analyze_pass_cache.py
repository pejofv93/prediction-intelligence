"""
services/sports-agent/analyzers/analyze_pass_cache.py

Lecturas de Firestore de UNA pasada de analyze (18-dic-2026, cuota gratis de Firestore: 50.000 lecturas
al día). La pasada (main._bg_analyze) abre un PassCache con begin() y lo cierra con end(); fuera de una
pasada (otros trabajos, tests, scripts) todo lee Firestore como antes.

  - upcoming_matches: la pasada lee los SCHEDULED/TIMED UNA vez. La guarda de cuotas por liga
    (_has_upcoming_matches_for_league de value_bet_engine y football_markets), la lista de torneos de
    tenis del pre-fetch y el nombre de equipo que falta en generate_signal salen de esa lectura en vez de
    volver a consultar la colección (mismos filtros: status SCHEDULED/TIMED + liga o deporte).
  - Documentos por id que se repiten en la pasada (standings/{liga} una vez por partido; team_stats de
    baloncesto y tenis, un equipo o jugador en varios partidos de la ventana de 7 días): cada uno se lee
    una vez y se reutiliza el snapshot (to_dict() devuelve una copia nueva en cada llamada). La pasada no
    escribe esas colecciones. La posición en tabla (_get_table_position) también se recuerda en la pasada.
  - team_corner_stats: por la copia incremental de match_preview_docs_cache (match_previews_cache/
    team_corner_stats): copia + solo lo escrito desde la pasada anterior (fdco_collector, su único
    escritor, pone loaded_at) + recuento; recarga completa si no cuadra y cada 28-32 días. Si la copia
    falla, lectura por documento como antes.

Contexto: el PassCache va en una ContextVar; las tareas que crea la pasada (asyncio.gather) lo heredan.
Los hilos de run_in_executor no heredan el contexto: quien lea desde un hilo toma current() en la
corrutina y se lo pasa a get_doc (ver basketball_analyzer / tennis_analyzer).
"""
from __future__ import annotations

import contextvars
import copy
import logging
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

TENNIS_PREFETCH_LIMIT = 100       # el .limit(100) de la consulta de torneos de tenis del pre-fetch
CORNER_COLL = "team_corner_stats"


class PassCache:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(timezone.utc)
        self.upcoming: Optional[list[tuple[str, dict]]] = None   # [(id, doc)] SCHEDULED/TIMED
        self._upcoming_by_id: dict[str, dict] = {}
        self._snaps: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()
        self.table_pos: dict[str, Optional[int]] = {}
        self._corner: Optional[dict] = None
        self._corner_state = "pendiente"      # pendiente | copia | fallida
        self.corner_info: dict = {}
        self.hits: Counter = Counter()

    # ── upcoming_matches ──────────────────────────────────────────────────────
    def set_upcoming(self, snaps: Iterable) -> None:
        """Lectura de la pasada: status in [SCHEDULED, TIMED], todos los deportes."""
        self.upcoming = [(s.id, s.to_dict() or {}) for s in snaps]
        self._upcoming_by_id = {doc_id: d for doc_id, d in self.upcoming}

    def upcoming_docs(self, league: str | None = None, sport: str | None = None) -> list[dict]:
        """Copias de los documentos de la lectura de la pasada que cumplen league == / sport == (como el
        filtro de igualdad de Firestore), en orden de id de documento (el de Firestore sin order_by)."""
        out = []
        for doc_id, d in sorted(self.upcoming or [], key=lambda x: x[0]):
            if league is not None and d.get("league") != league:
                continue
            if sport is not None and d.get("sport") != sport:
                continue
            out.append(copy.deepcopy(d))
        self.hits["upcoming"] += 1
        return out

    def upcoming_by_id(self, doc_id: str) -> Optional[dict]:
        d = self._upcoming_by_id.get(str(doc_id))
        if d is None:
            return None
        self.hits["upcoming"] += 1
        return copy.deepcopy(d)

    # ── documentos por id ─────────────────────────────────────────────────────
    def get_doc(self, coll: str, doc_id: str):
        key = (coll, str(doc_id))
        with self._lock:
            snap = self._snaps.get(key)
        if snap is not None:
            self.hits[coll] += 1
            return snap
        from shared.firestore_client import col
        snap = col(coll).document(str(doc_id)).get()      # si falla, sube como antes y no se guarda
        with self._lock:
            self._snaps.setdefault(key, snap)
        return snap

    # ── team_corner_stats ─────────────────────────────────────────────────────
    def corner_stats(self) -> Optional[dict]:
        """{doc_id: documento} de team_corner_stats por la copia incremental; None si no se pudo (y entonces
        se lee por documento, como antes). Se carga la primera vez que se pide en la pasada."""
        if self._corner_state == "pendiente":
            try:
                from analyzers import match_preview_docs_cache as dc
                self._corner, self.corner_info = dc.load(corner_source(), self.now, save=True)
                self._corner_state = "copia"
            except Exception as exc:
                logger.warning("analyze: copia de team_corner_stats no disponible (%s); lectura por documento",
                               type(exc).__name__)
                self._corner, self._corner_state = None, "fallida"
        if self._corner is not None:
            self.hits[CORNER_COLL] += 1
        return self._corner

    def summary(self) -> str:
        reused = ", ".join(f"{k}={v}" for k, v in sorted(self.hits.items())) or "ninguna"
        corner = self.corner_info.get("modo") or self._corner_state
        return (f"analyze: caché de la pasada — reutilizadas {reused}; team_corner_stats {corner} "
                f"({self.corner_info.get('leidos', 0)} leídos)")


_PASS: contextvars.ContextVar[Optional[PassCache]] = contextvars.ContextVar("analyze_pass", default=None)


def begin(now: datetime | None = None) -> contextvars.Token:
    return _PASS.set(PassCache(now))


def end(token: contextvars.Token) -> None:
    pc = _PASS.get()
    if pc is not None:
        try:
            logger.info(pc.summary())
        except Exception:
            pass
    _PASS.reset(token)


def current() -> Optional[PassCache]:
    return _PASS.get()


def get_doc(coll: str, doc_id: str, pc: Optional[PassCache] = None):
    """Snapshot de coll/doc_id: de la pasada si hay (pc o la del contexto), si no de Firestore."""
    pc = pc if pc is not None else current()
    if pc is not None:
        return pc.get_doc(coll, doc_id)
    from shared.firestore_client import col
    return col(coll).document(str(doc_id)).get()


def upcoming_for_league(league: str) -> Optional[list[dict]]:
    """Documentos SCHEDULED/TIMED de la liga desde la lectura de la pasada; None fuera de una pasada (o si la
    pasada aún no leyó upcoming_matches): quien llama consulta Firestore como antes."""
    pc = current()
    if pc is None or pc.upcoming is None:
        return None
    return pc.upcoming_docs(league=league)


# ── copia de team_corner_stats ─────────────────────────────────────────────────

def _project_corner(d: dict) -> dict:
    """Documento entero salvo el sello de carga; lo que no sea JSON pasa a texto (fdco_collector solo escribe
    texto y números, así que en la práctica no cambia nada)."""
    from analyzers.match_preview_docs_cache import STAMP
    return {k: (v if v is None or isinstance(v, (str, int, float, bool, list, dict)) else str(v))
            for k, v in d.items() if k != STAMP}


def corner_source():
    from analyzers import match_preview_docs_cache as dc
    return dc.Source(CORNER_COLL, CORNER_COLL, [], _project_corner, tag="analyze-v1")
