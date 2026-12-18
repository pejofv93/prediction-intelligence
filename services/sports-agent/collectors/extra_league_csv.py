"""
services/sports-agent/collectors/extra_league_csv.py
Almacén de ligas "extra" (fuera de football-data.co.uk) con el MISMO formato que un CSV de
football-data, para que las fichas de Europa (mp-e1) las lean igual que un CSV de mmz4281.

Lo rellena otro agente (cargadores en GitHub Actions desde ESPN y allsportsapi2); aquí solo se define
el formato y las funciones de guardar/leer. Interfaz fija (la usan los cargadores tal cual):

  EXTRA_DIVS  {código interno de división: país}
  CARDS_UNVERIFIED_DIVS  subconjunto cuyas tarjetas se leen siempre como ausentes (ver más abajo)
  COLLECTION  "extra_league_csv"; un doc por división y temporada: f"{div}_{season}" (season = código
              de football-data, '2627', '2526').
  Filas = dicts con las claves de un CSV de football-data (CSV_FIELDS): Date (dd/mm/YYYY), HomeTeam,
  AwayTeam, FTHG, FTAG, HTHG, HTAG, HS, AS, HST, AST, HF, AF, HC, AC, HY, AY, HR, AR. Valores str o
  int; vacío si falta. Convenciones (las del resto de ligas fuera de Inglaterra/Escocia): tarjetas =
  amarilla + roja (la 1ª amarilla de una doble SÍ cuenta) y HF/AF son faltas cometidas.

  save_rows(div, season, rows, source, dry_run=False) -> bool   escribe solo si cambió (hash)
  load_rows(div, season) -> list[dict] | None                   None si el doc no existe
  rows_to_csv(rows) -> str, csv_to_rows(text) -> list[dict]     puras

Doc: {"div", "season", "csv": bytes (texto CSV comprimido con zlib), "encoding": "zlib", "n", "source",
"hash", "updated_at"}. ~300 partidos ≈ 18 KB de texto ≈ 5 KB comprimido: muy lejos de 1 MiB.
Lecturas: load_rows = 1 lectura; save_rows = 1 lectura (+1 escritura si cambió).
"""
import base64
import csv
import hashlib
import io
import logging
import zlib
from datetime import datetime, timezone
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

EXTRA_DIVS: dict[str, str] = {"DK1": "DEN", "NO1": "NOR", "RO1": "ROU", "RS1": "SRB", "CZ1": "CZE",
                              "AL1": "ALB", "BG1": "BUL", "SW1": "SUI"}
# Ligas extra cuyas tarjetas NO se usan todavía (18-dic, decisión del usuario): salen de
# allsportsapi2/Sofascore y no sabemos si Sofascore omite el ítem de amarillas/rojas cuando vale 0 (si lo
# omite, "sin dato" sería en realidad 0 y excluir esos partidos inflaría las medias). Hasta saberlo, al leer
# (fdco_team_matches.team_rows_from_csv_row) sus tarjetas son SIEMPRE None con cards_missing=True, aunque
# el CSV traiga números: no entran en tarjetas de fichas ni de backtest; el resto de estadísticas sí.
# El CSV se guarda igual (vacío si no hay dato). Cómo se quita: mirar el diagnóstico de tarjetas por liga
# de la 1ª pasada de scripts/ops/extra_leagues_allsports_load.py (estado/resumen, "tarjetas"): si hay 0
# explícitos (yellow/red presentes con 0), Sofascore no omite ceros → quitar la liga de este conjunto
# (y, si en una liga nunca aparece el 0, decidir con el usuario). DK1/NO1 (ESPN, tarjetas explícitas) no
# están aquí.
CARDS_UNVERIFIED_DIVS: frozenset[str] = frozenset({"RO1", "RS1", "CZ1", "AL1", "BG1", "SW1"})
COLLECTION = "extra_league_csv"
CSV_FIELDS: tuple[str, ...] = ("Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "HTHG", "HTAG", "HS", "AS",
                               "HST", "AST", "HF", "AF", "HC", "AC", "HY", "AY", "HR", "AR")
MAX_BLOB_BYTES = 900_000          # tope del CSV comprimido (el doc entero tiene que caber en 1 MiB)


def doc_id(div: str, season: str) -> str:
    return f"{div}_{season}"


def _cell(v) -> str:
    return "" if v is None else str(v).strip()


def _sort_key(r: dict) -> tuple:
    d = _cell(r.get("Date"))
    parts = d.split("/")
    iso = f"{parts[2]}-{parts[1]:0>2}-{parts[0]:0>2}" if len(parts) == 3 else d
    return iso, _cell(r.get("HomeTeam")), _cell(r.get("AwayTeam"))


def rows_to_csv(rows: Iterable[dict]) -> str:
    """Filas → texto CSV con la cabecera CSV_FIELDS (otras claves se ignoran; None → vacío). Orden
    estable (fecha, local, visitante) para que el hash no cambie si el cargador da otro orden."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_FIELDS)
    for r in sorted(rows, key=_sort_key):
        w.writerow([_cell(r.get(k)) for k in CSV_FIELDS])
    return buf.getvalue()


def csv_to_rows(text: str) -> list[dict]:
    """Texto CSV → filas como csv.DictReader (igual que fetch_csv_rows de fdco_team_matches)."""
    return list(csv.DictReader(io.StringIO((text or "").lstrip("﻿"))))


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _compress(text: str) -> bytes:
    return zlib.compress(text.encode("utf-8"), 9)


def _decompress(blob) -> str:
    if isinstance(blob, str):                # por si un cargador lo guardó en base64
        blob = base64.b64decode(blob)
    return zlib.decompress(bytes(blob)).decode("utf-8")


def save_rows(div: str, season: str, rows: list[dict], source: str, dry_run: bool = False) -> bool:
    """Guarda las filas de una división y temporada si cambiaron (hash del CSV). Devuelve True si
    escribió (en dry_run: nunca escribe y devuelve False). Una división fuera de EXTRA_DIVS o un CSV
    demasiado grande no se guardan (log de error, False)."""
    from shared.firestore_client import col

    if div not in EXTRA_DIVS:
        logger.error("extra_league_csv: división desconocida %s: no se guarda", div)
        return False
    text = rows_to_csv(rows)
    h = text_hash(text)
    blob = _compress(text)
    if len(blob) > MAX_BLOB_BYTES:
        logger.error("extra_league_csv: %s_%s ocupa %d bytes comprimido (tope %d): no se guarda",
                     div, season, len(blob), MAX_BLOB_BYTES)
        return False
    ref = col(COLLECTION).document(doc_id(div, season))
    snap = ref.get()
    if snap.exists and (snap.to_dict() or {}).get("hash") == h:
        return False
    if dry_run:
        logger.info("extra_league_csv: %s_%s cambiaría (%d filas, dry-run)", div, season, len(rows))
        return False
    ref.set({"div": div, "season": season, "csv": blob, "encoding": "zlib", "n": len(rows),
             "source": source, "hash": h, "updated_at": datetime.now(timezone.utc).isoformat()})
    return True


def load_rows(div: str, season: str) -> Optional[list[dict]]:
    """Filas de una división y temporada (como csv.DictReader); None si el doc no existe o no se puede
    leer su CSV (log de error). 1 lectura."""
    from shared.firestore_client import col

    snap = col(COLLECTION).document(doc_id(div, season)).get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    try:
        return csv_to_rows(_decompress(d.get("csv") or b""))
    except Exception as exc:
        logger.error("extra_league_csv: CSV ilegible en %s_%s (%s)", div, season, type(exc).__name__)
        return None
