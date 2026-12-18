"""scripts/ops/acb_allsports_players_probe.py: tope de 2 peticiones, 0 Firestore y log sin datos."""
import importlib.util
import os

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "acb_allsports_players_probe", os.path.join(_ROOT, "scripts", "ops", "acb_allsports_players_probe.py"))
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)


class _Resp:
    def __init__(self, status, body, remaining="57"):
        self.status_code, self._body = status, body
        self.headers = {pr.REMAINING_HEADER: remaining}

    def json(self):
        if self._body is None:
            raise ValueError()
        return self._body


class _Client:
    def __init__(self, answers):
        self.answers, self.paths, self.headers = answers, [], []

    def get(self, url, headers=None):
        assert url.startswith(pr.BASE)
        path = url[len(pr.BASE):]
        self.paths.append(path)
        self.headers.append(headers)
        for prefix, resp in self.answers:
            if path.startswith(prefix):
                return resp
        return _Resp(404, {"message": "x"})


_LISTING = {"events": [
    {"id": 111, "status": {"type": "notstarted"}, "homeTeam": {"name": "Equipo Secreto"}},
    {"id": 222, "status": {"type": "finished"}, "homeScore": {"current": 88},
     "homeTeam": {"name": "Equipo Secreto"}, "awayTeam": {"name": "Rival Secreto"}},
], "hasNextPage": True}

_LINEUPS = {
    "home": {"players": [
        {"player": {"id": 7001, "name": "Jugador Secreto", "position": "G"}, "teamId": 4321,
         "substitute": False, "jerseyNumber": "13",
         "statistics": {"secondsPlayed": 1534, "points": 17, "rebounds": 5, "assists": 3,
                        "threePointsMade": 2}},
        {"player": {"id": 7002, "name": "Otro Secreto"}, "teamId": 4321, "substitute": True,
         "statistics": {}},
    ]},
    "away": {"players": [
        {"player": {"id": 7003, "name": "Tercero Secreto", "position": "C"}, "teamId": 8765,
         "substitute": True, "statistics": {"secondsPlayed": 600, "points": 0, "rebounds": None}},
    ]},
    "missingPlayers": [{"player": {"name": "Lesionado Secreto"}}],
}

_LIST_PATH = pr.listing_path(pr.DEFAULT_SEASON_ID, 0)


def test_rutas_exactas():
    assert _LIST_PATH == "/api/basketball/tournament/264/season/80922/matches/last/0"
    assert pr.lineups_path(222) == "/api/basketball/match/222/lineups"


def test_resumen_cuenta_campos_y_jugadores():
    s = pr.summarize(pr.players_of(_LINEUPS))
    assert s["players"] == 3 and s["with_stats"] == 2 and s["position"] == 2
    assert s["stats"] == {"secondsPlayed": 2, "points": 2, "rebounds": 1, "assists": 1,
                          "threePointsMade": 1}
    assert s["other"] == {"substitute": 3}       # teamId / jerseyNumber no se listan


def test_dos_peticiones_y_log_sin_nombres_ids_ni_cifras(capsys):
    client = _Client([("/api/basketball/tournament/", _Resp(200, _LISTING, "57")),
                      ("/api/basketball/match/222/lineups", _Resp(200, _LINEUPS, "56"))])
    assert pr.run(client, "k", pr.DEFAULT_SEASON_ID, 0) == 0
    assert client.paths == [_LIST_PATH, "/api/basketball/match/222/lineups"]
    assert all(h == {"x-rapidapi-key": "k", "x-rapidapi-host": pr.HOST} for h in client.headers)
    out = capsys.readouterr().out
    for secret in ("Secreto", "222", "111", "7001", "4321", "8765", "1534", "88", "17", "80922"):
        assert secret not in out
    assert "HTTP 200 · cuota restante según la API: 57" in out
    assert "cuota restante según la API: 56" in out
    assert "jugadores: 3" in out and "points: 2 de 3 jugadores" in out
    assert "threePointsMade: 1 de 3 jugadores" in out
    assert "Jugadores con estadísticas: SÍ" in out


def test_listado_sin_terminado_para_con_una():
    client = _Client([("/api/basketball/tournament/", _Resp(200, {"events": [
        {"id": 1, "status": {"type": "notstarted"}}]}))])
    assert pr.run(client, "k", pr.DEFAULT_SEASON_ID, 0) == 1
    assert client.paths == [_LIST_PATH]


def test_listado_con_error_para_con_una(capsys):
    client = _Client([("/api/basketball/tournament/", _Resp(429, None, "0"))])
    assert pr.run(client, "k", pr.DEFAULT_SEASON_ID, 0) == 1
    assert client.paths == [_LIST_PATH]
    assert "HTTP 429" in capsys.readouterr().out


def test_lineups_vacio_dice_no(capsys):
    client = _Client([("/api/basketball/tournament/", _Resp(200, _LISTING)),
                      ("/api/basketball/match/", _Resp(204, None))])
    pr.run(client, "k", pr.DEFAULT_SEASON_ID, 0)
    assert len(client.paths) == 2
    out = capsys.readouterr().out
    assert "jugadores: 0" in out and "Jugadores con estadísticas: NO" in out


def test_cabecera_rara_no_se_imprime(capsys):
    client = _Client([("/api/basketball/tournament/", _Resp(200, {"events": []}, "Secreto"))])
    pr.run(client, "k", pr.DEFAULT_SEASON_ID, 0)
    assert "Secreto" not in capsys.readouterr().out


def test_tercera_peticion_imposible():
    assert pr.MAX_REQUESTS == 2
    probe = pr.Probe(_Client([]), "k")
    probe.get("/a")
    probe.get("/b")
    with pytest.raises(pr.TooManyRequests):
        probe.get("/c")
    assert probe.done == 2


def test_sin_firestore():
    """Solo importa os/re/sys/collections/typing (+ httpx en main): nada de Firestore ni shared."""
    import ast
    tree = ast.parse(open(_spec.origin, encoding="utf-8").read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert mods <= {"__future__", "os", "re", "sys", "collections", "typing", "httpx"}
