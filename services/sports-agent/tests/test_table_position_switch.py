"""Penalización por posición en la tabla (5g-i) detrás de TABLE_POSITION_LIVE (18-dic-2026).

standings/{liga} guarda la tabla dentro de «teams»; la lectura de siempre busca team_id en la raíz y por
eso nunca ha encontrado nada. Con el interruptor APAGADO (por defecto) producción tiene que hacer
exactamente lo de antes: misma consulta, mismo None, misma señal. Con él encendido, la posición sale de
teams[str(team_id)] y la regla de siempre (Δ>6 → ×0.80, Δ>3 → ×0.90) se aplica. Sin red ni Firestore."""
import asyncio
import copy

import pytest

from analyzers import analyze_pass_cache as apc
from analyzers import value_bet_engine as vbe


# ── Firestore de mentira: where/limit/stream, document().get/set/update; cuenta lo leído ─────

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
        self.reads: dict[str, int] = {}
        self.queries: list[tuple] = []

    def _count(self, coll):
        self.reads[coll] = self.reads.get(coll, 0) + 1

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
                db.queries.append((name, tuple(self.filters)))
                out = [Snap(k, d) for k, d in sorted(db.colls.get(name, {}).items())
                       if all(d.get(f) == v for f, _op, v in self.filters)]
                for s in out[: self.lim] if self.lim is not None else out:
                    db._count(name)
                    yield s

            def document(self, doc_id):
                class Ref:
                    def get(self_inner):
                        db._count(name)
                        return Snap(doc_id, db.colls.get(name, {}).get(doc_id))

                    def set(self_inner, data, merge=False):
                        db.colls.setdefault(name, {})[doc_id] = copy.deepcopy(data)

                    def update(self_inner, data):
                        db.colls.setdefault(name, {}).setdefault(doc_id, {}).update(data)
                return Ref()

        return Q()


# Tabla de 20: el equipo 10 va 15.º, el 20 va 2.º, el 30 va 9.º. Puntos 40 − posición: ningún flag de
# MOTIVATION_CHECK (el 2.º solo saca 3 puntos al 5.º; nadie en los 3 últimos entre 10, 20 y 30).
_POS = {10: 15, 20: 2, 30: 9}
STANDINGS_ZZ = {"league": "ZZ", "total_teams": 20, "teams": {}}
_libres = iter(p for p in range(1, 21) if p not in _POS.values())
for _tid in [10, 20, 30] + list(range(100, 117)):
    _p = _POS.get(_tid) or next(_libres)
    STANDINGS_ZZ["teams"][str(_tid)] = {"team_id": _tid, "position": _p, "points": 40 - _p}


@pytest.fixture
def db(monkeypatch):
    import shared.firestore_client as fc
    fake = FakeDB({"standings": {"ZZ": copy.deepcopy(STANDINGS_ZZ)}})
    monkeypatch.setattr(fc, "col", fake.col)
    monkeypatch.setattr(vbe, "col", fake.col)
    vbe._STANDINGS_CACHE.clear()
    yield fake
    vbe._STANDINGS_CACHE.clear()


# ── el interruptor ─────────────────────────────────────────────────────────────

def test_interruptor_apagado_por_defecto():
    assert vbe.TABLE_POSITION_LIVE is False


def test_apagado_lectura_de_siempre(db):
    """Apagado: la misma consulta de siempre (team_id en la raíz) y, como la tabla va dentro, None."""
    assert vbe._get_table_position(10, "ZZ") is None
    assert vbe._get_table_position(20, "ZZ") is None
    assert db.queries == [("standings", (("team_id", "==", 10),)), ("standings", (("team_id", "==", 20),))]
    assert db.reads.get("standings", 0) == 0


def test_apagado_documento_con_team_id_en_la_raiz_igual_que_antes(db):
    """Si existiese un documento con team_id en la raíz (forma antigua), apagado lo sigue leyendo igual."""
    db.colls["standings"]["viejo"] = {"team_id": 7, "position": 4}
    assert vbe._get_table_position(7, "ZZ") == 4


def test_encendido_lee_la_tabla_de_dentro(db, monkeypatch):
    monkeypatch.setattr(vbe, "TABLE_POSITION_LIVE", True)
    assert vbe._get_table_position(10, "ZZ") == 15
    assert vbe._get_table_position("20", "ZZ") == 2
    assert vbe._get_table_position(99, "ZZ") is None          # equipo que no está
    assert vbe._get_table_position(10, "CL") is None          # liga sin tabla
    assert vbe._get_table_position(None, "ZZ") is None
    assert db.queries == []                                    # ya no consulta por team_id


def test_encendido_dentro_de_la_pasada_no_gasta_lecturas_de_mas(db, monkeypatch):
    """En la pasada el documento standings/{liga} se lee una vez (lo lee MOTIVATION_CHECK) y se reutiliza."""
    monkeypatch.setattr(vbe, "TABLE_POSITION_LIVE", True)
    tok = apc.begin()
    try:
        apc.get_doc("standings", "ZZ")                          # la lectura de MOTIVATION_CHECK
        got = [vbe._get_table_position(t, "ZZ") for t in (10, 20, 30, 10)]
    finally:
        apc.end(tok)
    assert got == [15, 2, 9, 15]
    assert db.reads == {"standings": 1}


@pytest.mark.parametrize("teams,tid,expected", [
    ({"5": {"position": 3}}, 5, 3), ({"5": {"position": "3"}}, "5", 3), ({"5": {"position": 0}}, 5, None),
    ({"5": {"position": None}}, 5, None), ({"5": {"position": "x"}}, 5, None), ({"5": 3}, 5, None),
    ({}, 5, None), (None, 5, None), ({"5": {"position": 3}}, None, None),
])
def test_posicion_desde_standings(teams, tid, expected):
    assert vbe._table_position_from_standings(teams, tid) == expected


def _regla_de_antes(sel, rival):
    """Copia literal del bloque 5g-i anterior al 18-dic (inline en _eval_side)."""
    conf, pen = 1.0, []
    if sel is not None and rival is not None:
        d = sel - rival
        if d > 6:
            conf = round(conf * 0.80, 4)
            pen.append(f"rival_position_better(rival={rival} sel={sel} Δ={d})(−20%)")
        elif d > 3:
            conf = round(conf * 0.90, 4)
            pen.append(f"rival_position_better(rival={rival} sel={sel} Δ={d})(−10%)")
    return conf, (pen[0] if pen else None)


def test_regla_igual_que_el_bloque_de_antes():
    vals = [None, 1, 2, 3, 4, 5, 7, 8, 10, 11, 18, 20, 24]
    for s in vals:
        for r in vals:
            assert vbe._table_position_penalty(s, r) == _regla_de_antes(s, r), (s, r)


# ── generate_signal entero: apagado = como si no hubiese tabla; encendido = penaliza ─────────

ENRICHED = {
    "match_id": "zz1", "sport": "football", "league": "ZZ", "home_team": "Local", "away_team": "Visitante",
    "home_team_id": 10, "away_team_id": 20, "match_date": "2099-01-01T18:00:00+00:00", "data_quality": "full",
    "poisson_home_win": 0.70, "poisson_draw": 0.18, "poisson_away_win": 0.12, "elo_home_win_prob": 0.60,
    "home_form_score": 60.0, "away_form_score": 55.0, "h2h_advantage": 0.1,
}


def _patch_engine(monkeypatch):
    async def _odds(*a, **k):
        return {"home_odds": 1.75, "away_odds": 5.00, "bookmaker": "prueba", "source": "prueba"}

    async def _alert(*a, **k):
        return False, False

    async def _ext(*a, **k):
        return {"confidence_adj": 1.0, "notes": []}

    monkeypatch.setattr(vbe, "load_weights", lambda: {})
    monkeypatch.setattr(vbe, "_get_weights_version", lambda: 1)
    monkeypatch.setattr(vbe, "ensemble_probability",
                        lambda em, w, team="home": {"prob": 0.6 if team == "home" else 0.2, "confidence": 0.90,
                                                    "signals": {}, "elo_sufficient": True})
    monkeypatch.setattr(vbe, "fetch_bookmaker_odds", _odds)
    monkeypatch.setattr(vbe, "_send_telegram_alert", _alert)
    monkeypatch.setattr(vbe, "_fetch_external_context", _ext)
    monkeypatch.setattr(vbe, "_log_filter_block", lambda *a, **k: None)
    monkeypatch.setattr(vbe, "_load_backtest_thresholds", lambda: {})
    monkeypatch.setattr(vbe, "_get_filter_params", lambda: copy.deepcopy(vbe._DEFAULT_FILTER_PARAMS))
    import analyzers.line_movement as lm
    monkeypatch.setattr(lm, "_detect_odds_movement",
                        lambda mid: {"flag": "NONE", "direction": None, "pct_change_6h": 0.0,
                                     "pct_change_24h": 0.0, "timeframe": None, "message": ""})


def _signal(db):
    tok = apc.begin()
    try:
        out = asyncio.run(vbe.generate_signal(copy.deepcopy(ENRICHED)))
    finally:
        apc.end(tok)
    h2h = [p for p in out if (p.get("market_type") or "h2h") == "h2h"]
    assert len(h2h) == 1
    return h2h[0]


_VOLATILE = ("created_at", "updated_at", "generated_at", "timestamp")


def _clean(p):
    return {k: v for k, v in p.items() if k not in _VOLATILE}


def test_generate_signal_apagado_igual_que_sin_tabla(db, monkeypatch):
    _patch_engine(monkeypatch)
    apagado = _signal(db)
    db.colls["standings"] = {}                                    # sin tabla en absoluto
    vbe._STANDINGS_CACHE.clear()
    sin_tabla = _signal(db)
    assert _clean(apagado) == _clean(sin_tabla)
    assert apagado["team_to_back"] == "Local" and apagado["confidence"] == pytest.approx(0.90)


def test_generate_signal_encendido_penaliza(db, monkeypatch):
    _patch_engine(monkeypatch)
    apagado = _signal(db)
    monkeypatch.setattr(vbe, "TABLE_POSITION_LIVE", True)
    encendido = _signal(db)
    # Local 15.º contra el 2.º: Δ = 13 > 6 → ×0.80 (0.90 → 0.72): baja de 🔥 (conf > 0.80) a ✅ (EV 0,225).
    assert apagado["confidence"] == pytest.approx(0.90)
    assert encendido["confidence"] == pytest.approx(0.72)
    assert encendido["ev"] == apagado["ev"] and encendido["calculated_prob"] == apagado["calculated_prob"]
