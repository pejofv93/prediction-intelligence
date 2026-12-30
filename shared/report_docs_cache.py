"""Carga incremental de colecciones enteras para el informe diario (22-dic, fase 2 del recorte de
lecturas de /daily-report).

El informe necesita agregados DE POR VIDA de shadow_trades (~2.500 docs) y de alerts_sent
type=polymarket (~1.900): antes los leía enteros cada día. Ahora:

  1. Cada escritura en esas colecciones pone STAMP (shared/shadow_engine; polymarket-agent:
     alert_engine y polymarket_resolver; desde c4f9c8f).
  2. Se guarda una copia comprimida de todos los documentos en CACHE_COLL (trozos de < 900 kB) y un
     documento de control con la hora de corte.
  3. Cada día: count() de la colección (1 lectura por cada 1.000 docs) + los trozos + los documentos
     con STAMP >= corte − OVERLAP. Si el número de documentos no cuadra (un borrado, un documento
     escrito sin marca), recarga completa.
  4. Cada FULL_EVERY días (28 desde el 28-dic; antes 7), recarga completa de todas formas, y antes compara con lo que habría dado la
     copia: deja en el log cuántos documentos difieren (comprobación de que el resultado es idéntico).
Cualquier error en la copia → lectura completa, como antes (el informe nunca se queda sin datos).
Coste de un día normal: unas 5-10 lecturas por colección y 0-3 escrituras.
"""
import base64
import json
import logging
import zlib
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

STAMP = "touched_at"
VERSION = 1
CACHE_COLL = "report_cache"
FULL_EVERY = timedelta(days=28)      # 28-dic: antes 7 (todas las escrituras de servicio llevan STAMP)
OVERLAP = timedelta(minutes=15)      # margen por relojes y escrituras en curso al cortar
CHUNK_BYTES = 900_000


def stamp() -> dict:
    """{STAMP: ahora (UTC)}, para añadir a un set/update."""
    return {STAMP: datetime.now(timezone.utc)}


# ── codificación (tipos de Firestore → JSON y vuelta) ─────────────────────────

def _enc(v):
    if isinstance(v, dict):
        return {k: _enc(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    if isinstance(v, datetime):
        return {"__ts__": (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat()}
    if isinstance(v, bytes):
        return {"__bytes__": base64.b64encode(v).decode()}
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    raise TypeError(f"tipo no soportado en la copia: {type(v).__name__}")


def _dec(v):
    if isinstance(v, dict):
        if len(v) == 1 and "__ts__" in v:
            return datetime.fromisoformat(v["__ts__"])
        if len(v) == 1 and "__bytes__" in v:
            return base64.b64decode(v["__bytes__"])
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def pack(docs: dict) -> list[bytes]:
    raw = json.dumps({k: _enc(d) for k, d in docs.items()}, ensure_ascii=False, sort_keys=True).encode()
    z = zlib.compress(raw, 9)
    return [z[i:i + CHUNK_BYTES] for i in range(0, len(z), CHUNK_BYTES)] or [b""]


def unpack(chunks: list[bytes]) -> dict:
    return {k: _dec(d) for k, d in json.loads(zlib.decompress(b"".join(chunks))).items()}


def _same(a: dict, b: dict) -> bool:
    return json.dumps(_enc(a), sort_keys=True) == json.dumps(_enc(b), sort_keys=True)


# ── Firestore ──────────────────────────────────────────────────────────────────

class FirestoreIO:
    def _q(self, coll: str, where: Optional[tuple]):
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = col(coll)
        if where:
            q = q.where(filter=FieldFilter(*where))
        return q

    def count(self, coll: str, where: Optional[tuple]) -> int:
        return int(self._q(coll, where).count().get()[0][0].value)

    def full(self, coll: str, where: Optional[tuple]) -> dict:
        from shared.firestore_client import iter_all
        return {s.id: (s.to_dict() or {}) for s in iter_all(coll, where=where)}

    def changed_since(self, coll: str, cut: datetime) -> Iterable[tuple]:
        # Solo el rango sobre STAMP (índice de un campo; sin índice compuesto). El filtro por tipo se
        # aplica después, en Python.
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        for s in col(coll).where(filter=FieldFilter(STAMP, ">=", cut)).stream():
            yield s.id, (s.to_dict() or {})

    def get_meta(self, name: str) -> Optional[dict]:
        from shared.firestore_client import col
        snap = col(CACHE_COLL).document(name).get()
        return snap.to_dict() if snap.exists else None

    def get_chunks(self, name: str, n: int) -> list[bytes]:
        from shared.firestore_client import col, get_client
        refs = [col(CACHE_COLL).document(f"{name}_{i}") for i in range(n)]
        by_id = {s.id: (s.to_dict() or {}) for s in get_client().get_all(refs) if s.exists}
        out = []
        for i in range(n):
            d = by_id.get(f"{name}_{i}")
            if not d or "z" not in d:
                raise ValueError(f"falta el trozo {i} de {name}")
            out.append(d["z"])
        return out

    def put(self, name: str, meta: dict, chunks: list[bytes], old_n: int) -> None:
        from shared.firestore_client import col, get_client
        batch = get_client().batch()
        for i, z in enumerate(chunks):
            batch.set(col(CACHE_COLL).document(f"{name}_{i}"), {"i": i, "z": z, "built_at": meta["cut"]})
        for i in range(len(chunks), old_n):
            batch.delete(col(CACHE_COLL).document(f"{name}_{i}"))
        batch.set(col(CACHE_COLL).document(name), meta)
        batch.commit()


def _matches(d: dict, where: Optional[tuple]) -> bool:
    if not where:
        return True
    f, op, v = where
    assert op == "==", "solo filtros de igualdad"
    return d.get(f) == v


def load(name: str, coll: str, where: Optional[tuple] = None, io=None,
         now: Optional[datetime] = None, full: Optional[Callable[[], dict]] = None) -> dict:
    """{id: doc} de la colección (con el filtro de igualdad `where`), por la copia incremental.
    Nunca lanza por la copia: ante cualquier error, lectura completa como antes.
    full: lectura completa del llamador ({id: doc}); None = io.full(coll, where)."""
    io = io or FirestoreIO()
    now = now or datetime.now(timezone.utc)
    meta = None
    inc = None            # lo que da la copia + cambios (None = no se pudo)
    changed = 0
    try:
        meta = io.get_meta(name)
        if meta and meta.get("version") == VERSION and meta.get("coll") == coll \
                and meta.get("where") == (list(where) if where else None):
            docs = unpack(io.get_chunks(name, int(meta["n_chunks"])))
            cut = meta["cut"] - OVERLAP
            for doc_id, d in io.changed_since(coll, cut):
                if not _matches(d, where):
                    # otro tipo de alerts_sent, o un documento que ya no cumple el filtro (p. ej. una
                    # señal de tendencias ya graduada, 30-dic): fuera de la copia
                    if docs.pop(doc_id, None) is not None:
                        changed += 1
                    continue
                if doc_id not in docs or not _same(docs[doc_id], d):
                    changed += 1
                docs[doc_id] = d
            total = io.count(coll, where)
            if len(docs) == total:
                inc = docs
            else:
                logger.info("report_cache %s: la copia tiene %d docs y la colección %d → recarga completa",
                            name, len(docs), total)
    except Exception as exc:
        logger.warning("report_cache %s: copia no utilizable (%s) → recarga completa", name, type(exc).__name__)
        inc = None

    expired = not meta or now - meta.get("full_at", now - FULL_EVERY) >= FULL_EVERY
    if inc is not None and not expired:
        if changed:
            try:
                _write(io, name, coll, where, inc, now, full_at=meta["full_at"], old_n=int(meta["n_chunks"]))
            except Exception as exc:
                logger.warning("report_cache %s: no se pudo guardar la copia (%s)", name, type(exc).__name__)
        logger.info("report_cache %s: %d docs desde la copia, %d cambiados", name, len(inc), changed)
        return inc

    full = full() if full is not None else io.full(coll, where)
    if inc is not None:
        diff = sum(1 for k in set(full) | set(inc) if k not in full or k not in inc or not _same(full[k], inc[k]))
        logger.info("report_cache %s: comprobación semanal: %d docs, %d distintos entre copia y colección",
                    name, len(full), diff)
    try:
        _write(io, name, coll, where, full, now, full_at=now, old_n=int((meta or {}).get("n_chunks") or 0))
    except Exception as exc:
        logger.warning("report_cache %s: no se pudo guardar la copia (%s)", name, type(exc).__name__)
    logger.info("report_cache %s: recarga completa, %d docs", name, len(full))
    return full


def _write(io, name, coll, where, docs, now, full_at, old_n) -> None:
    chunks = pack(docs)
    meta = {"version": VERSION, "coll": coll, "where": list(where) if where else None, "cut": now,
            "full_at": full_at, "n_chunks": len(chunks), "n_docs": len(docs)}
    io.put(name, meta, chunks, old_n)


def alerts_of_type(alert_type: str, full: Optional[Callable[[], dict]] = None) -> dict:
    """{id: doc} de alerts_sent con type == alert_type por la copia incremental (28-dic: learning,
    informes diario y semanal e historial por segmento; antes cada uno leía su parte entera). Nombre de
    la copia = el tipo (poly_alerts para polymarket, el nombre que ya usaba el informe diario)."""
    name = "poly_alerts" if alert_type == "polymarket" else alert_type
    return load(name, "alerts_sent", ("type", "==", alert_type), full=full)


def snaps_by_id(snaps) -> dict:
    """{id: dict} de snapshots (para el parámetro full de load)."""
    return {getattr(s, "id", f"_{i}"): (s.to_dict() or {}) for i, s in enumerate(snaps)}
