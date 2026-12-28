"""
conftest.py — Setup global para tests de sports-agent.

shared/config.py hace os.environ["GOOGLE_CLOUD_PROJECT"] (KeyError si no está): valores
de prueba antes de cualquier import. Ningún test habla con Firestore ni con la red.
"""
import os
import sys

os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")
os.environ.setdefault("FIRESTORE_COLLECTION_PREFIX", "test_")

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SERVICE_DIR = os.path.dirname(_TESTS_DIR)                         # sports-agent/
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SERVICE_DIR))     # prediction-intelligence-ok/

for _p in (_SERVICE_DIR, _PROJECT_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _sin_firestore_jugadores(monkeypatch):
    """Jugadores de Europa y copas (match_preview_players_ref.REF_LIVE = True): ningún test lee
    Firestore; la lectura devuelve vacío salvo que el test pase su propio read/players_loader."""
    from analyzers import match_preview_players_ref as pr
    monkeypatch.setattr(pr, "_read_season_docs", lambda coll, seasons: iter([]))


class _CopiaVacia:
    """match_preview_docs_cache sin Firestore: sin copia, colecciones vacías y guardar no hace nada."""

    def get_meta(self, name):
        return None

    def get_chunks(self, name, n):
        return []

    def put(self, name, meta, chunks, old_n):
        pass

    def full_read(self, src):
        return iter([])

    def changed_since(self, coll, cut, limit):
        return []

    def count(self, src):
        return 0


@pytest.fixture(autouse=True)
def _sin_firestore_copias(monkeypatch):
    """Copia incremental de las fichas (17-dic): ningún test lee ni escribe Firestore por ella; los tests
    de la copia pasan su propio io."""
    from analyzers import match_preview_docs_cache as dc
    monkeypatch.setattr(dc, "FirestoreIO", _CopiaVacia)


class _SinCopiaInforme:
    """shared/report_docs_cache sin Firestore (28-dic): la copia no está disponible, así que load() hace
    la lectura completa del llamador (el iter_all que sustituye cada test) y guardar no hace nada."""

    def get_meta(self, name):
        raise RuntimeError("sin copia en tests")

    def put(self, *a, **k):
        return None

    def full(self, coll, where):
        return {}


@pytest.fixture(autouse=True)
def _sin_copia_informe(monkeypatch):
    import shared.report_docs_cache as rdc
    monkeypatch.setattr(rdc, "FirestoreIO", _SinCopiaInforme)
