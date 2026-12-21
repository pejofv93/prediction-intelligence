"""shared/read_counter: reparto de lecturas por ruta (petición, tarea creada por ella e hilo) y
línea de log solo con nombres y números. Sin Firestore ni red."""
import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared import read_counter as rc


def _app():
    rc.READS.clear()
    rc._flushed.clear()
    app = FastAPI()
    rc._state["service"] = "prueba"
    done = asyncio.Event()

    @app.middleware("http")
    async def mw(request, call_next):
        token = rc._ROUTE.set(rc._route_name(request.url.path))
        try:
            return await call_next(request)
        finally:
            rc._ROUTE.reset(token)

    @app.get("/a")
    async def a():
        rc._add("col_a")
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: rc._add("col_hilo"))
        return {}

    @app.get("/b")
    async def b():
        async def bg():
            rc._add("col_bg", 3)
        await asyncio.create_task(bg())
        return {}
    return app


def test_reparto_por_ruta():
    rc.patch_executor()
    c = TestClient(_app())
    c.get("/a")
    c.get("/b")
    rc._add("suelta")
    assert rc.READS[("/a", "col_a")] == 1
    assert rc.READS[("/a", "col_hilo")] == 1
    assert rc.READS[("/b", "col_bg")] == 3
    assert rc.READS[("<sin ruta>", "suelta")] == 1


def test_linea_y_delta():
    rc.READS.clear()
    rc._flushed.clear()
    rc._state["service"] = "prueba"
    rc.READS[("/x", "c1")] = 5
    rc.READS[("/y", "c2")] = 2
    line = rc.report_line(force=True)
    assert line.startswith("lecturas Firestore (prueba) 7 documentos en ")
    assert "/x=5 [c1=5] | /y=2 [c2=2]" in line
    assert rc.report_line(force=True) is None          # nada nuevo
    rc.READS[("/x", "c1")] += 1
    assert "1 documentos" in rc.report_line(force=True)
    rc.READS[("/x", "c1")] += 1
    assert rc.report_line() is None                     # aún no tocan 5 min


def test_nombres_raros_no_salen():
    assert rc._route_name("/send-alert") == "/send-alert"
    assert rc._route_name("/x?y=<script>") == "<otra>"
    assert rc._coll_name("Equipo Raro") == "<otra>"
