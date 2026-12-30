"""shared/report_docs_cache: la copia incremental da exactamente lo mismo que leer la colección entera."""
from datetime import datetime, timedelta, timezone

import pytest

from shared import report_docs_cache as rc

T0 = datetime(2026, 12, 22, 7, 0, tzinfo=timezone.utc)


class FakeIO:
    def __init__(self, docs):
        self.docs = docs                 # {id: dict} de la "colección"
        self.store = {}
        self.reads = 0
        self.writes = 0
        self.fail_chunks = False

    def count(self, coll, where):
        self.reads += 1
        return sum(1 for d in self.docs.values() if rc._matches(d, where))

    def full(self, coll, where):
        out = {k: dict(d) for k, d in self.docs.items() if rc._matches(d, where)}
        self.reads += len(out)
        return out

    def changed_since(self, coll, cut):
        out = [(k, dict(d)) for k, d in self.docs.items() if d.get(rc.STAMP) and d[rc.STAMP] >= cut]
        self.reads += len(out)
        return out

    def get_meta(self, name):
        self.reads += 1
        return self.store.get(name)

    def get_chunks(self, name, n):
        if self.fail_chunks:
            raise ValueError("trozo roto")
        self.reads += n
        return [self.store[f"{name}_{i}"] for i in range(n)]

    def put(self, name, meta, chunks, old_n):
        for i, z in enumerate(chunks):
            self.store[f"{name}_{i}"] = z
        for i in range(len(chunks), old_n):
            self.store.pop(f"{name}_{i}", None)
        self.store[name] = dict(meta)
        self.writes += len(chunks) + 1


def _docs(n=50):
    return {f"d{i}": {"type": "polymarket" if i % 5 else "sports_sent", "result": ["win", "loss", None][i % 3],
                      "odds": 1.5 + i / 100, "n": i, "nested": {"a": [1, 2.5, None, "x"], "ok": True},
                      "sent_at": T0 - timedelta(days=i)} for i in range(n)}


W = ("type", "==", "polymarket")


def test_dia_a_dia_igual_que_lectura_completa_y_barato():
    io = FakeIO(_docs())
    first = rc.load("p", "alerts_sent", W, io=io, now=T0)
    assert first == io.full("alerts_sent", W)
    # Día 2: una alerta resuelta (con marca), una nueva, y una de otro tipo con marca (se ignora).
    io.docs["d1"] = {**io.docs["d1"], "result": "win", rc.STAMP: T0 + timedelta(hours=20)}
    io.docs["n1"] = {"type": "polymarket", "result": None, rc.STAMP: T0 + timedelta(hours=21)}
    io.docs["d5"] = {**io.docs["d5"], "x": 1, rc.STAMP: T0 + timedelta(hours=21)}
    io.reads = 0
    got = rc.load("p", "alerts_sent", W, io=io, now=T0 + timedelta(days=1))
    expected = {k: d for k, d in io.docs.items() if rc._matches(d, W)}
    assert got == expected
    assert io.reads < 10
    # Día 3: sin cambios → nada que escribir, mismo resultado.
    io.writes = 0
    assert rc.load("p", "alerts_sent", W, io=io, now=T0 + timedelta(days=2)) == expected
    assert io.writes == 0


def test_borrado_o_escritura_sin_marca_fuerza_recarga():
    io = FakeIO(_docs())
    rc.load("p", "alerts_sent", W, io=io, now=T0)
    del io.docs["d1"]
    assert rc.load("p", "alerts_sent", W, io=io, now=T0 + timedelta(days=1)) == io.full("alerts_sent", W)
    io.docs["sin_marca"] = {"type": "polymarket", "result": "win"}
    assert rc.load("p", "alerts_sent", W, io=io, now=T0 + timedelta(days=2)) == io.full("alerts_sent", W)


def test_comprobacion_semanal_detecta_cambios_sin_marca(caplog):
    io = FakeIO(_docs())
    rc.load("p", "alerts_sent", W, io=io, now=T0)
    io.docs["d1"] = {**io.docs["d1"], "result": "win"}          # cambio SIN marca (no debería pasar)
    caplog.set_level("INFO")
    got = rc.load("p", "alerts_sent", W, io=io, now=T0 + rc.FULL_EVERY)
    assert got == io.full("alerts_sent", W)
    assert "1 distintos" in caplog.text


def test_copia_rota_lee_entera():
    io = FakeIO(_docs())
    rc.load("p", "alerts_sent", W, io=io, now=T0)
    io.fail_chunks = True
    assert rc.load("p", "alerts_sent", W, io=io, now=T0 + timedelta(days=1)) == io.full("alerts_sent", W)


def test_sin_filtro_y_varios_trozos(monkeypatch):
    monkeypatch.setattr(rc, "CHUNK_BYTES", 200)
    io = FakeIO(_docs(80))
    got = rc.load("s", "shadow_trades", None, io=io, now=T0)
    assert got == io.docs
    assert io.store["s"]["n_chunks"] > 1
    io.docs = dict(list(io.docs.items())[:10])                     # muchos menos docs: trozos sobrantes fuera
    io.docs["d0"] = {**io.docs["d0"], rc.STAMP: T0 + timedelta(hours=1)}
    assert rc.load("s", "shadow_trades", None, io=io, now=T0 + timedelta(days=1)) == io.docs


def test_tipo_no_soportado_no_rompe():
    io = FakeIO({"a": {"type": "polymarket", "raro": object()}})
    got = rc.load("p", "alerts_sent", W, io=io, now=T0)
    assert list(got) == ["a"]


def test_pack_unpack_conserva_tipos():
    d = {"a": {"t": T0, "b": b"\x00\x01", "f": 1.0, "i": 1, "l": [T0, {"x": None}]}}
    assert rc.unpack(rc.pack(d)) == d
    assert isinstance(rc.unpack(rc.pack(d))["a"]["f"], float)


def test_documento_que_deja_de_cumplir_el_filtro_sale_sin_recarga():
    """Señales de tendencias pendientes (graded == False, 30-dic): la graduada sale de la copia y el
    recuento cuadra, sin recarga completa."""
    WP = ("graded", "==", False)
    io = FakeIO({f"s{i}": {"graded": False, "n": i} for i in range(30)})
    assert len(rc.load("tp", "trend_signals", WP, io=io, now=T0)) == 30
    io.docs["s3"] = {"graded": True, "n": 3, rc.STAMP: T0 + timedelta(hours=1)}
    io.docs["s4"] = {"graded": "caducada", "n": 4, rc.STAMP: T0 + timedelta(hours=1)}
    io.docs["s99"] = {"graded": False, "n": 99, rc.STAMP: T0 + timedelta(hours=2)}
    io.reads = 0
    got = rc.load("tp", "trend_signals", WP, io=io, now=T0 + timedelta(days=1))
    assert got == {k: d for k, d in io.docs.items() if rc._matches(d, WP)}
    assert "s3" not in got and "s4" not in got and "s99" in got
    assert io.reads < 10                                       # sin recarga completa
