"""Caché de una pasada de analyze (analyze_pass_cache, 18-dic, cuota gratis de Firestore): upcoming_matches
una vez, documentos por id repetidos una vez, team_corner_stats por la copia incremental. Comprueba que cada
lectura cambiada devuelve los mismos datos que la de antes y que se lee menos. Sin red ni Firestore."""
import asyncio
import copy
from datetime import datetime, timedelta, timezone

import pytest

from analyzers import analyze_pass_cache as apc
from analyzers import match_preview_docs_cache as dc
from tests.test_docs_cache import FakeIO

NOW = datetime.now(timezone.utc)


# ── Firestore de mentira (col / document / where / stream), cuenta lo leído ─────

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
        self.reads = {}

    def _count(self, coll, n=1):
        self.reads[coll] = self.reads.get(coll, 0) + n

    def col(self, name):
        db = self

        class Q:
            def __init__(self, filters=(), limit=None):
                self.filters, self.lim = list(filters), limit

            def where(self, filter=None, **_):
                return Q(self.filters + [(filter.field_path, filter.op_string, filter.value)], self.lim)

            def limit(self, n):
                return Q(self.filters, n)

            def stream(self):
                out = []
                for k in sorted(db.colls.get(name, {})):
                    d = db.colls[name][k]
                    ok = all((d.get(f) == v) if op == "==" else (d.get(f) in v) for f, op, v in self.filters)
                    if ok:
                        out.append(Snap(k, d))
                if self.lim is not None:
                    out = out[:self.lim]
                for s in out:
                    db._count(name)
                    yield s

            def document(self, doc_id):
                class Ref:
                    def get(self_inner):
                        db._count(name)
                        return Snap(doc_id, db.colls.get(name, {}).get(doc_id))
                return Ref()

        return Q()


def _iso(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def _upcoming():
    out = {}
    for i, (lg, h, sport) in enumerate([("PD", 10, "football"), ("PD", 70, "football"), ("PL", 30, "football"),
                                        ("PL", 100, "football"), ("SA", -5, "football"), ("BL1", 200, "football"),
                                        ("ATP", 5, "tennis"), ("WTA", 20, "tennis"), ("NBA", 12, "basketball")]):
        out[f"m{i:03d}"] = {"match_id": f"m{i:03d}", "league": lg, "sport": sport, "status": "SCHEDULED",
                            "match_date": _iso(h), "home_team": f"L{i}", "away_team": f"V{i}"}
    out["m900"] = {"match_id": "m900", "league": "PD", "sport": "football", "status": "SCHEDULED", "match_date": ""}
    out["m901"] = {"match_id": "m901", "league": "FL1", "sport": "football", "status": "SCHEDULED",
                   "match_date": "fecha-rota"}
    out["m902"] = {"match_id": "m902", "league": "FL1", "sport": "football", "status": "FINISHED",
                   "match_date": _iso(3)}
    return out


@pytest.fixture
def db(monkeypatch):
    import shared.firestore_client as fc
    from analyzers import basketball_analyzer, tennis_analyzer, value_bet_engine
    fake = FakeDB({"upcoming_matches": _upcoming(),
                   "team_stats": {"bball_1": {"x": 1}, "bball_2": {"x": 2}, "bball_3": {"x": 3},
                                  "p1": {"y": 1}, "p2": {"y": 2}},
                   "standings": {"PD": {"teams": {"1": {"position": 1, "points": 30}}}},
                   "team_corner_stats": {}})
    monkeypatch.setattr(fc, "col", fake.col)
    for mod in (value_bet_engine, basketball_analyzer, tennis_analyzer):
        monkeypatch.setattr(mod, "col", fake.col)
    return fake


def _in_pass(fn):
    """Ejecuta fn() dentro de una pasada con la lectura de upcoming_matches hecha como en main."""
    import shared.firestore_client as fc
    from google.cloud.firestore_v1.base_query import FieldFilter
    tok = apc.begin(NOW)
    try:
        raw = list(fc.col("upcoming_matches").where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"]))
                   .stream())
        apc.current().set_upcoming(raw)
        return fn()
    finally:
        apc.end(tok)


# ── upcoming_matches ────────────────────────────────────────────────────────────

CASES = [(lg, h) for lg in ("PD", "PL", "SA", "BL1", "FL1", "ATP", "NBA", "XX") for h in (24, 48)]


@pytest.mark.parametrize("modname", ["value_bet_engine", "football_markets"])
def test_guarda_por_liga_igual_con_y_sin_pasada(db, modname):
    import importlib
    mod = importlib.import_module(f"analyzers.{modname}")
    fuera = [mod._has_upcoming_matches_for_league(lg, h) for lg, h in CASES]
    assert db.reads["upcoming_matches"] > 0
    db.reads.clear()
    dentro = _in_pass(lambda: [mod._has_upcoming_matches_for_league(lg, h) for lg, h in CASES])
    assert dentro == fuera
    assert fuera.count(True) >= 3 and fuera.count(False) >= 3          # el caso no es trivial
    n_sched = sum(1 for d in _upcoming().values() if d["status"] in ("SCHEDULED", "TIMED"))
    assert db.reads == {"upcoming_matches": n_sched}                      # solo la lectura de la pasada


def test_torneos_de_tenis_igual_que_la_consulta(db):
    import shared.firestore_client as fc
    from google.cloud.firestore_v1.base_query import FieldFilter
    antes = [s.to_dict() for s in fc.col("upcoming_matches").where(filter=FieldFilter("sport", "==", "tennis"))
             .where(filter=FieldFilter("status", "in", ["SCHEDULED", "TIMED"])).limit(1).stream()]
    dentro = _in_pass(lambda: apc.current().upcoming_docs(sport="tennis")[:1])
    assert dentro == antes and len(antes) == 1
    todos = _in_pass(lambda: apc.current().upcoming_docs(sport="tennis")[:apc.TENNIS_PREFETCH_LIMIT])
    assert [d["league"] for d in todos] == ["ATP", "WTA"]


def test_copias_independientes(db):
    def run():
        a = apc.current().upcoming_docs(league="PD")
        a[0]["league"] = "cambiado"
        return apc.current().upcoming_docs(league="PD"), apc.current().upcoming_by_id("m000")
    b, by_id = _in_pass(run)
    assert all(d["league"] == "PD" for d in b) and by_id["league"] == "PD"


def test_fuera_de_pasada_no_hay_cache():
    assert apc.current() is None and apc.upcoming_for_league("PD") is None


# ── documentos por id ──────────────────────────────────────────────────────────

def test_baloncesto_un_equipo_se_lee_una_vez(db):
    from analyzers import basketball_analyzer as ba
    games = [{"match_id": "g1", "home_team_id": "1", "away_team_id": "2"},
             {"match_id": "g2", "home_team_id": "2", "away_team_id": "3"},
             {"match_id": "g3", "home_team_id": "1", "away_team_id": "3"}]

    async def run_all():
        return [await ba.generate_basketball_signals(g) for g in games]

    fuera = asyncio.run(run_all())
    assert db.reads["team_stats"] == 6
    db.reads.clear()

    async def in_pass():
        tok = apc.begin(NOW)
        try:
            return await run_all()
        finally:
            apc.end(tok)
    assert asyncio.run(in_pass()) == fuera                # sin raw_matches: [] en los dos casos
    assert db.reads["team_stats"] == 3


def test_tenis_un_jugador_se_lee_una_vez(db):
    seen = []

    async def go():
        pc = apc.current()
        for a, b in (("p1", "p2"), ("p1", "p3")):
            s1, s2 = await asyncio.gather(*(asyncio.get_event_loop().run_in_executor(
                None, lambda i=i: apc.get_doc("team_stats", i, pc)) for i in (a, b)))
            seen.append((s1.to_dict(), s2.to_dict()))

    async def in_pass():
        tok = apc.begin(NOW)
        try:
            await go()
        finally:
            apc.end(tok)
    asyncio.run(in_pass())
    assert db.reads["team_stats"] == 3
    assert seen == [({"y": 1}, {"y": 2}), ({"y": 1}, None)]


def test_tenis_lee_por_la_cache_de_la_pasada():
    """generate_tennis_signals lee team_stats por get_doc con la caché tomada en la corrutina."""
    from pathlib import Path
    from analyzers import tennis_analyzer as ta
    src = Path(ta.__file__).read_text(encoding="utf-8")
    assert '_pass_get_doc("team_stats", home_id, _pc)' in src and '_pass_get_doc("team_stats", away_id, _pc)' in src
    assert 'col("team_stats").document(home_id).get()' not in src


def test_snapshot_reutilizado_da_copias(db):
    def run():
        a = apc.get_doc("standings", "PD").to_dict()
        a["teams"]["1"]["position"] = 99
        b = apc.get_doc("standings", "PD")
        c = apc.get_doc("standings", "CL")                 # no existe: también se recuerda
        d = apc.get_doc("standings", "CL")
        return b.to_dict(), c.exists, d.exists
    db.reads.clear()
    b, c, d = _in_pass(run)
    assert b["teams"]["1"]["position"] == 1 and (c, d) == (False, False)
    assert db.reads["standings"] == 2


def test_standings_de_generate_signal_por_la_cache():
    from pathlib import Path
    from analyzers import value_bet_engine as vbe
    src = Path(vbe.__file__).read_text(encoding="utf-8")
    assert '_standings_doc = _pass_get_doc("standings", league)' in src
    assert 'col("standings").document(league).get()' not in src


def test_posicion_en_tabla_recuerda_el_no_hay_dato(db):
    from analyzers import value_bet_engine as vbe
    vbe._STANDINGS_CACHE.clear()
    fuera = [vbe._get_table_position(1, "PD"), vbe._get_table_position(1, "PD")]
    db.reads.clear()
    dentro = _in_pass(lambda: [vbe._get_table_position(1, "PD"), vbe._get_table_position(1, "PD"),
                               vbe._get_table_position(None, "PD")])
    assert fuera == [None, None] and dentro == [None, None, None]
    assert db.reads.get("standings", 0) == 0     # la consulta vacía no devuelve documentos…
    assert apc.PassCache().table_pos == {}


def test_posicion_en_tabla_con_dato_igual(db):
    from analyzers import value_bet_engine as vbe
    vbe._STANDINGS_CACHE.clear()
    db.colls["standings"]["x"] = {"team_id": 7, "position": 4}
    fuera = vbe._get_table_position(7, "PD")
    vbe._STANDINGS_CACHE.clear()
    dentro = _in_pass(lambda: vbe._get_table_position(7, "PD"))
    assert fuera == dentro == 4
    vbe._STANDINGS_CACHE.clear()


# ── team_corner_stats por la copia incremental ─────────────────────────────────

def _corner(i, stamp=None):
    d = {"league": "PD", "team": f"Equipo {i}", "season": 2027, "updated_at": "2026-12-18T06:00:00+00:00",
         "home_corners": 5.25 + i, "away_corners": 4.0, "home_yellows": 2.1, "away_yellows": 2.0,
         "home_reds": 0.0, "away_reds": 0.1, "home_shots": 13.4, "away_shots": 10, "home_matches": 8,
         "away_matches": 7, "home_corners_conceded": 4.4, "away_corners_conceded": 6.0}
    if stamp:
        d[dc.STAMP] = stamp
    return d


def _corner_db():
    return {f"PD_equipo_{i}": _corner(i) for i in range(40)}


def _load_pair(home, away, pc=None):
    from analyzers import corners_bookings as cb

    async def go():
        if pc is None:
            return await cb._load_team_stats("PD", home, away)
        tok = apc._PASS.set(pc)
        try:
            return await cb._load_team_stats("PD", home, away)
        finally:
            apc._PASS.reset(tok)
    return asyncio.run(go())


def test_corners_igual_por_la_copia_y_menos_lecturas(db, monkeypatch):
    db.colls["team_corner_stats"] = _corner_db()
    pairs = [("Equipo 1", "Equipo 2"), ("Equipo 3", "Equipo 1"), ("Equipo 39", "No Existe")]
    fuera = [_load_pair(h, a) for h, a in pairs]
    assert db.reads["team_corner_stats"] == 6 and fuera[2][1] == {}

    io = FakeIO(db.colls["team_corner_stats"])
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    db.reads.clear()
    pc = apc.PassCache(NOW)
    dentro = [_load_pair(h, a, pc) for h, a in pairs]
    assert dentro == fuera                                          # mismos datos (tipos incluidos)
    assert [[type(v) for v in d.values()] for p in dentro for d in p] == \
        [[type(v) for v in d.values()] for p in fuera for d in p]
    assert db.reads.get("team_corner_stats", 0) == 0 and io.reads["full"] == 40 and io.puts == 1

    # Pasada siguiente: copia + solo lo escrito desde la anterior + recuento
    io.reset()
    io.coll["PD_equipo_2"] = _corner(2, stamp=dc.stamp_now()) | {"home_corners": 9.75}
    pc2 = apc.PassCache(datetime.now(timezone.utc))
    h, a = _load_pair("Equipo 1", "Equipo 2", pc2)
    assert a["home_corners"] == 9.75 and dc.STAMP not in a and h == fuera[0][0]
    assert io.reads["full"] == 0 and io.total() == 4               # estado, trozo, cambiado, recuento
    # La copia se carga una sola vez por pasada
    io.reset()
    _load_pair("Equipo 5", "Equipo 6", pc2)
    assert io.total() == 0


def test_corners_si_la_copia_falla_lee_por_documento(db, monkeypatch):
    db.colls["team_corner_stats"] = _corner_db()

    def boom():
        raise RuntimeError("504")
    monkeypatch.setattr(dc, "load", lambda *a, **k: boom())
    pc = apc.PassCache(NOW)
    assert _load_pair("Equipo 1", "Equipo 2", pc) == _load_pair("Equipo 1", "Equipo 2")
    assert db.reads["team_corner_stats"] == 4


def test_corners_copias_independientes(db, monkeypatch):
    io = FakeIO(_corner_db())
    monkeypatch.setattr(dc, "FirestoreIO", lambda: io)
    pc = apc.PassCache(NOW)
    h, _ = _load_pair("Equipo 1", "Equipo 2", pc)
    h["home_corners"] = -1
    h2, _ = _load_pair("Equipo 1", "Equipo 2", pc)
    assert h2["home_corners"] == 6.25


def test_fdco_collector_pone_loaded_at(monkeypatch):
    import shared.firestore_client as fc
    from collectors import fdco_collector as fd
    written = {}

    class Coll:
        def document(self, doc_id):
            class Ref:
                def set(self_inner, doc):
                    written[doc_id] = doc
            return Ref()
    monkeypatch.setattr(fc, "col", lambda name: Coll())

    async def rows(lg, season):
        return [{"HomeTeam": "Betis", "AwayTeam": "Sevilla", "HC": "5", "AC": "3", "HY": "2", "AY": "1",
                 "HR": "0", "AR": "0", "HS": "10", "AS": "8", "HST": "4", "AST": "2", "HF": "12", "AF": "11",
                 "HTHG": "1", "HTAG": "0", "Date": "13/12/2026"}]
    monkeypatch.setattr(fd, "fetch_league_csv", rows)
    assert asyncio.run(fd.collect_and_save("PD", 2027)) == 2
    assert all(d[dc.STAMP] >= "2026-01-01T00:00:00Z" for d in written.values())


def test_unico_escritor_de_team_corner_stats():
    """Si alguien más escribiera team_corner_stats sin loaded_at, la copia se quedaría vieja (el recuento no ve
    las modificaciones): fdco_collector es el único que la escribe; corners_bookings y trend_finder la leen."""
    from pathlib import Path
    root = Path(apc.__file__).resolve().parents[3]
    files = set()
    for base in ("services", "scripts", "shared"):
        for p in (root / base).rglob("*.py"):
            if "tests" in p.parts:
                continue
            if "team_corner_stats" in p.read_text(encoding="utf-8", errors="ignore").replace(" ", "") and \
                    'col("team_corner_stats")' in p.read_text(encoding="utf-8", errors="ignore"):
                files.add(p.name)
    assert files == {"fdco_collector.py", "corners_bookings.py", "trend_finder.py"}, files
    for name in ("corners_bookings.py", "trend_finder.py"):
        txt = (root / "services/sports-agent/analyzers" / name).read_text(encoding="utf-8")
        for line in txt.splitlines():
            if 'col("team_corner_stats")' in line:
                assert ".get()" in line or ".where(" in line, line


def test_recarga_semanal_propia():
    assert dc.FULL_EVERY <= dc.full_every(apc.CORNER_COLL) < dc.FULL_EVERY + timedelta(hours=96)
