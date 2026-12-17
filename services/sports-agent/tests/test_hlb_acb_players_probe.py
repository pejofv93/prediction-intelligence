"""scripts/ops/hlb_acb_players_probe.py: tope de 2 peticiones, contador de cuota y log sin datos."""
import importlib.util
import os

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "hlb_acb_players_probe", os.path.join(_ROOT, "scripts", "ops", "hlb_acb_players_probe.py"))
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)


class _Resp:
    def __init__(self, status, body, remaining="90"):
        self.status_code, self._body = status, body
        self.headers = {"x-ratelimit-requests-remaining": remaining}

    def json(self):
        if self._body is None:
            raise ValueError()
        return self._body


class _Client:
    def __init__(self, answers):
        self.answers, self.paths = answers, []

    def get(self, url, headers=None):
        path = url.replace(pr.hb.HLB_BASE, "")
        self.paths.append(path)
        for prefix, resp in self.answers:
            if path.startswith(prefix):
                return resp
        return _Resp(404, {"message": "x"})


class _Snap:
    def __init__(self, d):
        self._d = d
        self.exists = d is not None

    def to_dict(self):
        return self._d


class _Quota:
    """Contador en memoria: misma clave y mismo track_call que el cargador."""

    def __init__(self, used=0):
        self.used, self.reads, self.calls = used, 0, []

    def _col(self):
        q = self

        class _Doc:
            def get(self_inner):
                q.reads += 1
                return _Snap({"used": q.used})

        class _C:
            def document(self_inner, key):
                assert key.startswith("highlightly_basketball_")
                return _Doc()
        return _C()

    def track_call(self, api, remaining=None):
        assert api == "highlightly_basketball"
        self.used += 1
        self.calls.append(remaining)


_BOX = [{"team": {"id": 1, "name": "Equipo Secreto"},
         "players": [{"id": 7, "name": "Jugador Secreto", "minutesPlayed": "25:10",
                      "statistics": [{"displayName": "Points", "value": 17},
                                     {"displayName": "Total Rebounds", "value": 5},
                                     {"displayName": "Assists", "value": None},
                                     {"displayName": "3 Pointers Made", "value": 3}]},
                     {"id": 8, "name": "Otro Secreto", "minutesPlayed": "",
                      "statistics": {"points": 0, "assists": 2}}]},
        {"team": {"id": 2, "name": "Rival Secreto"}, "players": []}]


def test_resumen_cuenta_campos_y_jugadores():
    s = pr.summarize(pr.find_players(_BOX))
    assert s["players"] == 2
    assert s["canon"] == {"puntos": 2, "rebotes": 1, "asistencias": 1, "triples": 1, "minutos": 1}
    assert "name" not in s["fields"] and "id" not in s["fields"]


def test_log_sin_nombres_ni_valores(capsys):
    client = _Client([("/box-score/", _Resp(200, _BOX))])
    q = _Quota()
    assert pr.run(client, "k", q, "123", None, "box-score") == 0
    out = capsys.readouterr().out
    for secret in ("Secreto", "123", "17", "25:10"):
        assert secret not in out
    assert "HTTP 200" in out and "jugadores: 2" in out
    assert client.paths == ["/box-score/123"]      # con jugadores no hace la segunda
    assert q.used == 1 and q.reads == 1 and q.calls == ["90"]


def test_sin_match_id_busca_y_hace_dos_como_maximo(capsys):
    listing = {"data": [{"id": 5, "state": {"description": "Scheduled"}},
                        {"id": 9, "state": {"description": "Finished"}}]}
    client = _Client([("/matches?", _Resp(200, listing)), ("/box-score/9", _Resp(404, {"message": "no"}))])
    q = _Quota()
    assert pr.run(client, "k", q, None, 2025, "box-score") == 0
    assert client.paths == [f"/matches?leagueId={pr.hb.ACB_LEAGUE_ID}&season=2025&limit=5&offset=0",
                            "/box-score/9"]
    assert q.used == 2
    out = capsys.readouterr().out
    assert "HTTP 404" in out and "Jugadores con estadísticas: NO" in out


def test_con_match_id_sin_jugadores_prueba_la_otra_ruta_y_para():
    client = _Client([("/box-score/", _Resp(404, None)), ("/matches/", _Resp(200, [{"id": 1}]))])
    q = _Quota()
    pr.run(client, "k", q, "4", None, "box-score")
    assert client.paths == ["/box-score/4", "/matches/4"] and q.used == 2


def test_tercera_peticion_imposible():
    probe = pr.Probe(_Client([]), "k", _Quota())
    probe.get("/a")
    probe.get("/b")
    with pytest.raises(pr.TooManyRequests):
        probe.get("/c")


def test_contador_agotado_no_pide_nada():
    client = _Client([])
    q = _Quota(used=pr.hb.HLB_DAILY_LIMIT)
    pr.run(client, "k", q, "4", None, "box-score")
    assert client.paths == [] and q.used == pr.hb.HLB_DAILY_LIMIT
