"""enriched_matches tras el archivo del 13-dic-2026: los partidos con match_date anterior a ARCHIVE_CUTOFF
salieron de Firestore a un fichero comprimido (scripts/ops/enriched_archive_export.py; copia en el PC,
C:\\Users\\Usuario\\copias_firestore_2026-12-13\\enriched_archive\\enriched_matches_old.jsonl.gz).

Para las herramientas manuales que miraban la colección entera (signal_count, diagnose-data,
run_analyze_local): leen de Firestore solo desde una fecha (match_date es texto ISO, así que basta
comparar con "AAAA-MM-DD") y, si la ventana empieza antes del corte, completan con el fichero cuando se
les pasa (ENRICHED_ARCHIVE=ruta); si no, avisan de que lo anterior al corte falta.
"""
import gzip
import json
import os
from typing import Iterator, Optional

ARCHIVE_CUTOFF = "2026-10-14"        # match_date < esto → solo en el fichero


def _plain(v):
    """Tipos marcados del exportador → valores simples (fecha → texto ISO; el resto se deja)."""
    if isinstance(v, dict):
        if set(v) == {"__ts__"}:
            return v["__ts__"]
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return v


def iter_archive(path: str) -> Iterator[tuple[str, dict]]:
    """(id, datos) del fichero de archivo; las fechas, como texto ISO."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            yield row["id"], _plain(row["data"])


def enriched_since(since_day: str, archive_path: Optional[str] = None, col=None) -> tuple[list[tuple[str, dict]], str]:
    """[(id, datos)] de enriched_matches con match_date ≥ since_day ("AAAA-MM-DD") y un aviso ("" si no
    hace falta). Firestore: consulta por match_date. Antes del corte: el fichero, si se pasa."""
    from google.cloud.firestore_v1.base_query import FieldFilter
    if col is None:
        from shared.firestore_client import col
    out = [(d.id, d.to_dict() or {})
           for d in col("enriched_matches").where(filter=FieldFilter("match_date", ">=", since_day)).stream()]
    note = ""
    if since_day < ARCHIVE_CUTOFF:
        archive_path = archive_path or os.environ.get("ENRICHED_ARCHIVE") or None
        if archive_path and os.path.exists(archive_path):
            seen = {i for i, _ in out}
            out += [(i, d) for i, d in iter_archive(archive_path)
                    if i not in seen and str(d.get("match_date") or "") >= since_day]
        else:
            note = (f"aviso: los partidos anteriores a {ARCHIVE_CUTOFF} están archivados fuera de Firestore; "
                    "sin ENRICHED_ARCHIVE el recuento de esa parte sale corto")
    return out, note
