"""Almacén de ligas extra (collectors/extra_league_csv): conversión CSV y guardar/leer con un Firestore
FALSO (monkeypatch de shared.firestore_client). Datos inventados. Sin red."""
import sys
import types
import zlib

from collectors import extra_league_csv as xl
from collectors.fdco_team_matches import _to_team_rows


def _row(day="03/08/2026", home="Nordia FK", away="Sudia IF", **kw):
    base = {"Date": day, "HomeTeam": home, "AwayTeam": away, "FTHG": 2, "FTAG": 1, "HTHG": 1, "HTAG": 0,
            "HS": 14, "AS": 9, "HST": 5, "AST": 3, "HF": 11, "AF": 13, "HC": 6, "AC": 4, "HY": 2, "AY": 3,
            "HR": 0, "AR": 1}
    base.update(kw)
    return base


class _Snap:
    def __init__(self, data):
        self._d = data

    @property
    def exists(self):
        return self._d is not None

    def to_dict(self):
        return dict(self._d) if self._d is not None else None


class _Ref:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def get(self):
        self.store["_reads"] = self.store.get("_reads", 0) + 1
        return _Snap(self.store.get(self.key))

    def set(self, data):
        self.store["_writes"] = self.store.get("_writes", 0) + 1
        self.store[self.key] = dict(data)


class _Col:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def document(self, doc_id):
        return _Ref(self.store, (self.name, doc_id))


def _fake_fs(monkeypatch):
    store: dict = {}
    fake = types.ModuleType("shared.firestore_client")
    fake.col = lambda name: _Col(store, name)
    fake.get_client = lambda: None
    monkeypatch.setitem(sys.modules, "shared.firestore_client", fake)
    return store


def test_interfaz_fija():
    assert xl.EXTRA_DIVS == {"DK1": "DEN", "NO1": "NOR", "RO1": "ROU", "RS1": "SRB", "CZ1": "CZE",
                             "AL1": "ALB", "BG1": "BUL", "SW1": "SUI"}
    assert xl.COLLECTION == "extra_league_csv" and xl.doc_id("DK1", "2627") == "DK1_2627"


def test_ida_y_vuelta_csv_como_dictreader_y_orden_estable():
    rows = [_row(day="10/08/2026", home="B"), _row(day="03/08/2026", home="A", HR=None, extra="x")]
    text = xl.rows_to_csv(rows)
    assert text.splitlines()[0] == ",".join(xl.CSV_FIELDS)
    back = xl.csv_to_rows(text)
    assert [r["HomeTeam"] for r in back] == ["A", "B"]                     # ordenado por fecha
    assert back[0]["HR"] == "" and "extra" not in back[0] and back[0]["FTHG"] == "2"
    assert xl.rows_to_csv(list(reversed(rows))) == text                    # mismo hash con otro orden
    assert xl.csv_to_rows("﻿" + text)[0]["Date"] == "03/08/2026"


def test_filas_del_almacen_valen_para_fdco_con_tarjetas_y_faltas():
    back = xl.csv_to_rows(xl.rows_to_csv([_row()]))
    tr = _to_team_rows(back, "DK1", "2627")
    home, away = tr
    assert home["match_date"] == "2026-08-03" and home["team"] == "Nordia FK" and away["side"] == "away"
    assert home["fouls_for"] == 11 and home["fouls_total"] == 24             # HF/AF son faltas
    assert away["cards_for"] == 4 and home["cards_total"] == 6               # amarilla + roja
    assert home["cards_convention"] == "second_yellow_counts_yellow_plus_red"
    assert home["ht_goals_for"] == 1
    # partido sin estadísticas completas: fuera (igual que un CSV de football-data)
    assert _to_team_rows(xl.csv_to_rows(xl.rows_to_csv([_row(HS="")])), "DK1", "2627") == []


def test_guardar_solo_si_cambia_y_leer(monkeypatch):
    store = _fake_fs(monkeypatch)
    assert xl.load_rows("DK1", "2627") is None
    rows = [_row(), _row(day="10/08/2026", home="Sudia IF", away="Nordia FK")]
    assert xl.save_rows("DK1", "2627", rows, "espn", dry_run=True) is False
    assert store.get("_writes", 0) == 0
    assert xl.save_rows("DK1", "2627", rows, "espn") is True
    doc = store[("extra_league_csv", "DK1_2627")]
    assert doc["n"] == 2 and doc["source"] == "espn" and doc["div"] == "DK1" and doc["season"] == "2627"
    assert isinstance(doc["csv"], bytes) and len(doc["csv"]) < 1_000_000 and doc["hash"] and doc["updated_at"]
    assert xl.save_rows("DK1", "2627", list(reversed(rows)), "espn") is False   # mismo contenido
    assert store["_writes"] == 1
    assert xl.save_rows("DK1", "2627", rows + [_row(day="17/08/2026")], "espn") is True
    got = xl.load_rows("DK1", "2627")
    assert len(got) == 3 and got[0]["HomeTeam"] == "Nordia FK" and set(got[0]) == set(xl.CSV_FIELDS)


def test_division_desconocida_y_csv_en_base64_o_roto(monkeypatch):
    import base64
    store = _fake_fs(monkeypatch)
    assert xl.save_rows("XX1", "2627", [_row()], "x") is False and store.get("_writes", 0) == 0
    text = xl.rows_to_csv([_row()])
    store[("extra_league_csv", "NO1_2627")] = {"csv": base64.b64encode(zlib.compress(text.encode())).decode()}
    assert len(xl.load_rows("NO1", "2627")) == 1
    store[("extra_league_csv", "RO1_2627")] = {"csv": b"no es zlib"}
    assert xl.load_rows("RO1", "2627") is None


def test_tamano_temporada_grande_cabe_de_sobra():
    rows = [_row(day=f"{1 + i % 28:02d}/{1 + i // 28 % 12:02d}/2026", home=f"Equipo {i % 16}",
                 away=f"Rival {i % 15}") for i in range(400)]
    assert len(zlib.compress(xl.rows_to_csv(rows).encode(), 9)) < 100_000
