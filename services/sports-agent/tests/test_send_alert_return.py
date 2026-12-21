"""_send_telegram_alert devuelve SIEMPRE (enviada, sombra), también cuando el bot no la envía.
Hasta el 21-dic las salidas tempranas devolvían False a secas: con cada 409 (duplicada/tardía)
o 502, baloncesto (sent, _ = ...) lanzaba TypeError. Sin red."""
import asyncio

from analyzers import value_bet_engine as vbe


class _Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body or {}

    def json(self):
        return self._body


def _client_returning(resp):
    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): return resp
    return _Client


def _call(monkeypatch, resp):
    monkeypatch.setattr(vbe, "TELEGRAM_BOT_URL", "http://bot")
    monkeypatch.setattr(vbe, "CLOUD_RUN_TOKEN", "t")
    monkeypatch.setattr(vbe.httpx, "AsyncClient", _client_returning(resp))
    return asyncio.run(vbe._send_telegram_alert({"x": 1}))


def test_409_y_502_devuelven_tupla(monkeypatch):
    for code in (409, 502, 400):
        sent, shadow = _call(monkeypatch, _Resp(code, {"sent": False, "reason": "duplicate"}))
        assert (sent, shadow) == (False, False)


def test_enviada_y_sombra(monkeypatch):
    assert _call(monkeypatch, _Resp(200, {"sent": True, "reason": "sent"})) == (True, False)
    assert _call(monkeypatch, _Resp(202, {"sent": False, "reason": "shadow"})) == (False, True)


def test_sin_configuracion_devuelve_tupla(monkeypatch):
    monkeypatch.setattr(vbe, "TELEGRAM_BOT_URL", "")
    assert asyncio.run(vbe._send_telegram_alert({"x": 1})) == (False, False)
