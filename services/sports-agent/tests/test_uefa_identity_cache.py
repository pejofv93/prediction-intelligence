"""collect.uefa: mapa de identidad guardado en api_meta y reconstruido solo si cambia el número de
documentos de team_stats o caduca (13-dic, cuota gratis de Firestore)."""
import json
from datetime import datetime, timedelta, timezone

import pytest


class _Agg:
    def __init__(self, n):
        self.value = n


class _Snap:
    def __init__(self, d):
        self._d, self.exists = d, d is not None

    def to_dict(self):
        return dict(self._d or {})


class _Doc:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def get(self):
        return _Snap(self.store.get(self.key))

    def set(self, data):
        self.store[self.key] = data


class _Col:
    def __init__(self, name, fake):
        self.name, self.fake = name, fake

    def count(self):
        fake = self.fake

        class Q:
            def get(self_inner):
                return [[_Agg(len(fake.team_docs))]]
        return Q()

    def document(self, key):
        return _Doc(self.fake.meta, key)


class _Fake:
    def __init__(self, team_docs):
        self.team_docs, self.meta, self.full_reads = team_docs, {}, 0

    def col(self, name):
        return _Col(name, self)

    def iter_all(self, name):
        assert name == "team_stats"
        self.full_reads += 1
        return [_Snap(d) for d in self.team_docs]


@pytest.fixture
def fake(monkeypatch):
    import shared.firestore_client as fc
    f = _Fake([{"team_id": 1, "team_name": "Real Betis"}, {"team_id": 2, "team_name": "Lille"},
               {"team_id": "b1", "team_name": "Baskonia", "sport": "basketball"}])
    monkeypatch.setattr(fc, "col", f.col)
    monkeypatch.setattr(fc, "iter_all", f.iter_all)
    return f


def test_reutiliza_el_mapa_si_team_stats_no_cambia(fake):
    import main
    first = main._uefa_identity_map()
    assert fake.full_reads == 1 and fake.meta["uefa_identity_map"]["n_docs"] == 3
    assert sorted(first.values()) == ["1", "2"]                    # solo fútbol
    assert main._uefa_identity_map() == first
    assert fake.full_reads == 1                                     # la 2ª vez, sin leer team_stats


def test_reconstruye_si_hay_un_equipo_nuevo_o_caduca(fake):
    import main
    main._uefa_identity_map()
    fake.team_docs.append({"team_id": 3, "team_name": "Como"})
    assert "3" in main._uefa_identity_map().values() and fake.full_reads == 2
    old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    fake.meta["uefa_identity_map"]["built_at"] = old
    main._uefa_identity_map()
    assert fake.full_reads == 3


def test_mapa_guardado_roto_se_reconstruye(fake):
    import main
    fake.meta["uefa_identity_map"] = {"n_docs": 3, "built_at": "basura", "map_json": "{"}
    assert sorted(main._uefa_identity_map().values()) == ["1", "2"] and fake.full_reads == 1
    assert json.loads(fake.meta["uefa_identity_map"]["map_json"])
