"""Contador de lecturas de Firestore por ruta HTTP y colección (21-dic-2026, cuota gratis).

El mismo recuento que job_runner.install_read_counter de sports-agent (documentos que devuelve
Firestore = lo que se factura como lecturas; Query.stream/get, DocumentReference.get y
Client.get_all, síncronos y asíncronos), pero repartido por la ruta HTTP que las provoca:
  - install(app, service): parchea el cliente y añade un middleware que marca la ruta de cada
    petición (ContextVar). Las tareas que la petición crea (asyncio.create_task) y lo que manda a
    un hilo con run_in_executor heredan la ruta: las lecturas en segundo plano de /odds-check o
    /run-resolve cuentan para su ruta aunque terminen después de la respuesta.
  - Cada FLUSH_EVERY_S (al acabar una petición) y al apagarse la instancia escribe en el log una
    línea con lo leído desde la anterior, solo si hay algo:
      lecturas Firestore (<servicio>) <N> documentos en <M> min; por ruta: /a=<n> [col=<n>, …] | …
    Solo nombres de ruta y de colección y números (nada de valores). Las consultas count() no
    devuelven documentos y no se cuentan (cuestan 1 lectura por cada 1.000 entradas de índice).
Solo cuenta y escribe esa línea: nunca cambia lo que se lee ni para el servicio.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import time
from collections import Counter

logger = logging.getLogger("read_counter")

FLUSH_EVERY_S = 300
_ROUTE: contextvars.ContextVar[str] = contextvars.ContextVar("fs_read_route", default="<sin ruta>")
READS: Counter = Counter()        # (ruta, colección) → documentos
_flushed: Counter = Counter()
_state = {"installed": False, "last": time.monotonic(), "service": ""}


def _coll_name(path_id: str) -> str:
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    name = path_id[len(prefix):] if prefix and path_id.startswith(prefix) else path_id
    return name if re.match(r"^[a-z_][a-z0-9_]{0,40}$", name or "") else "<otra>"


def _route_name(path: str) -> str:
    return path if re.match(r"^/[A-Za-z0-9_\-/]{0,60}$", path or "") else "<otra>"


def _add(coll: str, n: int = 1) -> None:
    READS[(_ROUTE.get(), coll)] += n


def install_client_patches() -> None:
    """Parchea las clases del cliente de Firestore (una vez por proceso)."""
    if _state["installed"]:
        return
    from google.cloud.firestore_v1 import async_document, async_query, document, query
    from google.cloud.firestore_v1.async_client import AsyncClient
    from google.cloud.firestore_v1.client import Client

    def q_name(q) -> str:
        return _coll_name(getattr(getattr(q, "_parent", None), "id", "") or "<otra>")

    def doc_name(ref) -> str:
        parts = getattr(ref, "_path", ()) or ()
        return _coll_name(parts[-2] if len(parts) >= 2 else "<otra>")

    orig_stream = query.Query.stream

    def stream(self, *a, **k):
        name = q_name(self)
        for snap in orig_stream(self, *a, **k):
            _add(name)
            yield snap
    query.Query.stream = stream

    orig_astream = async_query.AsyncQuery.stream

    async def astream(self, *a, **k):
        name = q_name(self)
        async for snap in orig_astream(self, *a, **k):
            _add(name)
            yield snap
    async_query.AsyncQuery.stream = astream

    orig_get = document.DocumentReference.get

    def get(self, *a, **k):
        _add(doc_name(self))
        return orig_get(self, *a, **k)
    document.DocumentReference.get = get

    orig_aget = async_document.AsyncDocumentReference.get

    async def aget(self, *a, **k):
        _add(doc_name(self))
        return await orig_aget(self, *a, **k)
    async_document.AsyncDocumentReference.get = aget

    orig_get_all = Client.get_all

    def get_all(self, references, *a, **k):
        for snap in orig_get_all(self, references, *a, **k):
            _add(doc_name(snap.reference))
            yield snap
    Client.get_all = get_all

    orig_aget_all = AsyncClient.get_all

    async def aget_all(self, references, *a, **k):
        async for snap in orig_aget_all(self, references, *a, **k):
            _add(doc_name(snap.reference))
            yield snap
    AsyncClient.get_all = aget_all

    patch_executor()
    _state["installed"] = True


def patch_executor() -> None:
    """run_in_executor no copia el contexto al hilo (asyncio.to_thread sí): sin esto, lo que se
    lee en un hilo quedaría como "<sin ruta>". Una vez por proceso."""
    import asyncio
    if _state.get("executor"):
        return
    orig_rie = asyncio.base_events.BaseEventLoop.run_in_executor

    def run_in_executor(self, executor, func, *args):
        return orig_rie(self, executor, contextvars.copy_context().run, func, *args)
    asyncio.base_events.BaseEventLoop.run_in_executor = run_in_executor
    _state["executor"] = True


def report_line(force: bool = False) -> str | None:
    """Línea con lo leído desde la anterior (None si nada o si no toca todavía)."""
    now = time.monotonic()
    if not force and now - _state["last"] < FLUSH_EVERY_S:
        return None
    delta = Counter(READS)
    delta.subtract(_flushed)
    delta = Counter({k: v for k, v in delta.items() if v > 0})
    minutes = (now - _state["last"]) / 60
    _state["last"] = now
    if not delta:
        return None
    _flushed.update(delta)
    by_route: dict[str, Counter] = {}
    for (route, coll), n in delta.items():
        by_route.setdefault(route, Counter())[coll] += n
    parts = []
    for route, c in sorted(by_route.items(), key=lambda kv: -sum(kv[1].values())):
        cols = ", ".join(f"{k}={v}" for k, v in c.most_common(12))
        parts.append(f"{route}={sum(c.values())} [{cols}]")
    return (f"lecturas Firestore ({_state['service']}) {sum(delta.values())} documentos en "
            f"{minutes:.0f} min; por ruta: " + " | ".join(parts))


def flush(force: bool = False) -> None:
    try:
        line = report_line(force)
        if line:
            logger.info(line)
    except Exception as exc:
        logger.warning("contador de lecturas: %s", type(exc).__name__)


def install(app, service: str) -> None:
    """Contador + middleware de ruta + volcado periódico y al apagar. Nunca lanza."""
    _state["service"] = service
    try:
        install_client_patches()
    except Exception as exc:
        logger.warning("contador de lecturas no disponible (%s)", type(exc).__name__)
        return

    @app.middleware("http")
    async def _fs_read_route(request, call_next):
        token = _ROUTE.set(_route_name(request.url.path))
        try:
            return await call_next(request)
        finally:
            _ROUTE.reset(token)
            flush()

    @app.on_event("shutdown")
    async def _fs_read_flush() -> None:
        flush(force=True)
