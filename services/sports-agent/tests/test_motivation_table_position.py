"""analyze_motivation (context_analyzer) detrás de TABLE_POSITION_LIVE (18-dic-2026).

Mismo fallo que value_bet_engine: la lectura de siempre busca team_id en la raíz de standings, pero la tabla
va dentro de «teams». Con el interruptor APAGADO (por defecto) tiene que hacer exactamente lo de antes (mismas
consultas, ningún flag); encendido, la posición y el total de equipos salen de standings/{liga}.teams.
Sin red ni Firestore."""
import asyncio
import copy

import pytest

from analyzers import context_analyzer as ca
from analyzers import value_bet_engine as vbe


class Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return copy.deepcopy(self._data) if self._data is not None else None


class FakeDB:
    def __init__(self, colls):
        self.colls = colls
        self.queries: list[tuple] = []
        self.gets: list[tuple] = []

    def col(self, name):
        db = self

        class Q:
            def __init__(self, filters=(), lim=None):
                self.filters, self.lim = list(filters), lim

            def where(self, filter=None, **_):
                return Q(self.filters + [(filter.field_path, filter.op_string, filter.value)], self.lim)

            def limit(self, n):
                return Q(self.filters, n)

            def stream(self):
                db.queries.append((name, tuple(f[:2] for f in self.filters)))
                out = [Snap(k, d) for k, d in sorted(db.colls.get(name, {}).items())
                       if all(f[1] != "==" or d.get(f[0]) == f[2] for f in self.filters)]
                yield from (out[: self.lim] if self.lim is not None else out)

            def document(self, doc_id):
                class Ref:
                    def get(self_inner):
                        db.gets.append((name, doc_id))
                        return Snap(doc_id, db.colls.get(name, {}).get(doc_id))
                return Ref()

        return Q()


# Tabla de 20: el equipo 10 va 19.º (zona de descenso), el 20 va 8.º.
STANDINGS_ZZ = {"league": "ZZ", "teams": {}}
_POS = {10: 19, 20: 8}
_libres = iter(p for p in range(1, 21) if p not in _POS.values())
for _tid in [10, 20] + list(range(100, 118)):
    STANDINGS_ZZ["teams"][str(_tid)] = {"team_id": _tid, "position": _POS.get(_tid) or next(_libres)}


@pytest.fixture
def db(monkeypatch):
    import shared.firestore_client as fc
    fake = FakeDB({"standings": {"ZZ": copy.deepcopy(STANDINGS_ZZ)}})
    monkeypatch.setattr(fc, "col", fake.col)
    return fake


def _run(match):
    return asyncio.run(ca.analyze_motivation(match, {"confidence": 0.6, "kelly_fraction": 0.02}))


def test_interruptor_apagado_por_defecto():
    assert vbe.TABLE_POSITION_LIVE is False


def test_apagado_igual_que_antes(db):
    sig = _run({"home_team_id": 10, "away_team_id": 20, "league": "ZZ"})
    assert "motivation_boost" not in sig and "rotation_risk" not in sig
    standings_q = [q for q in db.queries if q[0] in ("standings", "team_stats")]
    assert standings_q == [
        ("standings", (("team_id", "=="),)), ("team_stats", (("team_id", "=="),)),
        ("standings", (("team_id", "=="),)), ("team_stats", (("team_id", "=="),)),
    ]
    assert ("standings", "ZZ") not in db.gets


def test_encendido_lee_la_tabla_de_dentro(db, monkeypatch):
    monkeypatch.setattr(vbe, "TABLE_POSITION_LIVE", True)
    sig = _run({"home_team_id": 10, "away_team_id": 20, "league": "ZZ"})
    assert sig.get("motivation_boost") is True                 # el 19.º de 20 está en descenso
    assert not [q for q in db.queries if q[0] in ("standings", "team_stats")]
    assert ("standings", "ZZ") in db.gets


def test_encendido_sin_liga_o_sin_equipo_no_hace_nada(db, monkeypatch):
    monkeypatch.setattr(vbe, "TABLE_POSITION_LIVE", True)
    assert "motivation_boost" not in _run({"home_team_id": 10, "league": "CL"})     # liga sin tabla
    assert "motivation_boost" not in _run({"home_team_id": 99, "league": "ZZ"})     # equipo que no está
    assert "motivation_boost" not in _run({"home_team_id": 10})                     # sin liga
    assert ca._motivation_standings_live(20, "ZZ") == {"position": 8, "total_teams": 20}
