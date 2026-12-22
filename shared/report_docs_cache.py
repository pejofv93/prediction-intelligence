"""Marca de cambio para la carga incremental del informe diario (22-dic).

Cada escritura en shadow_trades (shared/shadow_engine) y en alerts_sent type=polymarket
(polymarket-agent: alert_engine y polymarket_resolver) pone STAMP = hora UTC de la escritura. Con
ella, el informe diario lee solo lo que cambió desde su última copia en vez de la colección entera.
"""
from datetime import datetime, timezone

STAMP = "touched_at"


def stamp() -> dict:
    """{STAMP: ahora (UTC)}, para añadir a un set/update."""
    return {STAMP: datetime.now(timezone.utc)}
