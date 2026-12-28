"""
conftest.py — Setup global para tests de polymarket-agent.

Debe correr ANTES de cualquier import de groq_analyzer o shared.*.
Orden garantizado por pytest: conftest.py se carga antes que los test modules.
"""
import os
import sys
from unittest.mock import MagicMock

# ── 1. Variables de entorno requeridas ────────────────────────────────────────
# shared/config.py hace os.environ["GOOGLE_CLOUD_PROJECT"] (KeyError si no está).
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")
os.environ.setdefault("GROQ_API_KEY", "test-key-not-real")
os.environ.setdefault("FIRESTORE_COLLECTION_PREFIX", "")

# ── 2. Rutas sys.path ─────────────────────────────────────────────────────────
_TESTS_DIR   = os.path.dirname(os.path.abspath(__file__))
_SERVICE_DIR = os.path.dirname(_TESTS_DIR)                         # polymarket-agent/
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SERVICE_DIR))     # prediction-intelligence-ok/

for _p in (_SERVICE_DIR, _PROJECT_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ── 3. Mock de google.cloud ───────────────────────────────────────────────────
# shared/firestore_client.py importa `from google.cloud import firestore` al nivel
# de módulo. Mockearlo en sys.modules previene el error de conexión a GCP.
# Este mock se aplica ANTES de que cualquier test importe shared.firestore_client.
_gcloud_mock = MagicMock()
for _mod in (
    "google",
    "google.cloud",
    "google.cloud.firestore",
    "google.cloud.firestore_v1",
    "google.cloud.firestore_v1.base_query",
    "google.api_core",
    "google.api_core.exceptions",
    "grpc",
):
    sys.modules.setdefault(_mod, _gcloud_mock)


# ── 4. Estado de mercado en Gamma ─────────────────────────────────────────────
# analyze_market y check_and_alert consultan Gamma (scanner.fetch_market_state)
# antes de analizar/enviar. En tests no hay red: por defecto el mercado está
# abierto; los tests que prueban el cierre parchean su propio estado.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _gamma_market_open(monkeypatch):
    async def _open(market_id):
        return {"open": True, "reason": None, "closed_time": None, "game_start_time": None}

    import scanner
    monkeypatch.setattr(scanner, "fetch_market_state", _open)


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
