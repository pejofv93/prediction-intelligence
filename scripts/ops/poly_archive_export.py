"""Exporta a ficheros comprimidos lo que se va a archivar de Polymarket (22-dic, OK del usuario: dejar
Firestore por debajo de 1 GiB). SOLO LECTURA: no borra ni cambia nada.

  - poly_price_history con timestamp anterior a hoy − CORTE_DIAS (30): una consulta por rango de
    timestamp (una lectura por documento exportado).
  - poly_markets cerrados: closed == True, o end_date ya pasada (Polymarket está en pausa: muchos
    mercados terminaron después del último escaneo y siguen con closed=false). Se lee la colección
    entera (una lectura por documento) y solo se exportan los cerrados.
Las predicciones (poly_predictions) NO se tocan.

Por partes (24-dic, regla del usuario: ningún día por encima de 50.000 lecturas contando todo):
  PARTE=contar   solo recuentos con count();
  PARTE=precios  historial de precios con timestamp en (DESDE, CORTE_FECHA), como mucho TOPE lecturas;
                 al llegar al tope se descarta el último grupo de documentos con el mismo timestamp
                 (puede no estar completo) y se imprime el cursor «siguiente desde» para la parte
                 siguiente (timestamp > cursor: sin huecos; un timestamp con nanosegundos solo
                 podría repetir documentos, nunca perderlos);
  PARTE=mercados poly_markets entero (falla antes de leer si el count() pasa del TOPE).
CORTE_FECHA (AAAA-MM-DD, fijo para todas las partes) sustituye a CORTE_DIAS en las exportaciones.

Salida en OUT_DIR (el workflow la cifra entera para bajarla al PC):
  - poly_price_history_old.jsonl.gz y poly_markets_closed.jsonl.gz: una línea por documento
    {"id": ..., "data": {...}} con los tipos de Firestore marcados (firestore_backup_export.encode);
  - manifest.json: corte, recuentos, bytes, sha256 de cada fichero y de su lista de ids ordenados.
En IDS_DIR (va a la caché privada de Actions, no al artefacto público) las dos listas de ids, para
que poly_archive_delete.py borre exactamente eso sin volver a leer.
Log: solo números y fechas. Entorno: OUT_DIR, IDS_DIR, PARTE, CORTE_FECHA, CORTE_DIAS, DESDE, TOPE,
FIRESTORE_COLLECTION_PREFIX, GOOGLE_CLOUD_PROJECT.
"""
import datetime as dt
import gzip
import hashlib
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from firestore_backup_export import encode  # noqa: E402


def ids_sha(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def as_utc(v):
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, str) and v:
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    return None


def market_closed(data: dict, now: dt.datetime) -> str | None:
    """Motivo por el que el mercado está cerrado, o None si sigue abierto / sin fecha."""
    if data.get("closed") is True:
        return "closed"
    end = as_utc(data.get("end_date"))
    if end is not None and end < now:
        return "end_date_pasada"
    return None


MAX_TOPE = 15000


def cut_at_tope(rows: list, tope: int) -> tuple[list, bool]:
    """rows: [(id, data, ts)] en orden de timestamp. Si hay tope o más filas, recorta a tope y quita el
    último grupo con el mismo timestamp (puede estar incompleto). Devuelve (filas, terminado)."""
    if len(rows) < tope:
        return rows, True
    rows = rows[:tope]
    last = rows[-1][2]
    while rows and rows[-1][2] == last:
        rows.pop()
    if not rows:
        raise ValueError("un mismo timestamp tiene TOPE documentos o más: sube el TOPE")
    return rows, False


def parse_cutoff(value: str, now: dt.datetime) -> dt.datetime:
    """CORTE_FECHA AAAA-MM-DD → medianoche UTC; nunca más reciente que hoy − 30 días."""
    c = dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    if c > now - dt.timedelta(days=30):
        raise ValueError("CORTE_FECHA más reciente que hoy − 30 días")
    return c


def _write(path: str, snaps_data) -> tuple[list[str], int]:
    ids, size = [], 0
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for sid, data in snaps_data:
            line = json.dumps({"id": sid, "data": encode(data)}, ensure_ascii=False, default=str)
            fh.write(line + "\n")
            ids.append(sid)
            size += len(line.encode("utf-8"))
    return ids, size


def _sha_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    from google.cloud import firestore
    from google.cloud.firestore_v1.base_query import FieldFilter
    out_dir = os.environ.get("OUT_DIR", "poly_archive")
    ids_dir = os.environ.get("IDS_DIR", "poly_archive_ids")
    parte = os.environ.get("PARTE") or ("contar" if os.environ.get("SOLO_CONTAR") == "si" else "")
    if parte not in ("contar", "precios", "mercados"):
        print("PARTE debe ser contar, precios o mercados")
        return 1
    prefix = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
    now = dt.datetime.now(dt.timezone.utc)
    try:
        if os.environ.get("CORTE_FECHA"):
            cutoff = parse_cutoff(os.environ["CORTE_FECHA"], now)
        elif parte == "contar":
            days = int(os.environ.get("CORTE_DIAS", "30"))
            if not 30 <= days <= 3650:
                raise ValueError("CORTE_DIAS fuera de 30-3650")
            cutoff = now - dt.timedelta(days=days)
        else:
            raise ValueError("las exportaciones por partes necesitan CORTE_FECHA fija")
        tope = int(os.environ.get("TOPE") or 0)
        if parte != "contar" and not 1 <= tope <= MAX_TOPE:
            raise ValueError(f"TOPE fuera de 1-{MAX_TOPE}")
        desde = as_utc(os.environ["DESDE"]) if os.environ.get("DESDE") else None
        if os.environ.get("DESDE") and desde is None:
            raise ValueError("DESDE no es una fecha ISO")
    except ValueError as e:
        print(f"Entrada inválida: {e}")
        return 1
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    ph, pm = db.collection(f"{prefix}poly_price_history"), db.collection(f"{prefix}poly_markets")

    def cnt(q) -> int:
        return int(q.count().get()[0][0].value)

    if parte == "contar":
        # Solo recuentos (count(): ~1 lectura por cada 1.000 entradas de índice), sin exportar nada.
        print(f"poly_price_history: total {cnt(ph)} · anteriores a {cutoff.date()} "
              f"{cnt(ph.where(filter=FieldFilter('timestamp', '<', cutoff)))}")
        print(f"poly_markets: total {cnt(pm)} · closed=true {cnt(pm.where(filter=FieldFilter('closed', '==', True)))}"
              f" · end_date pasada {cnt(pm.where(filter=FieldFilter('end_date', '<', now)))}")
        return 0

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(ids_dir, exist_ok=True)
    manifest = {"exported_at": now.isoformat(), "parte": parte, "cutoff": cutoff.isoformat(), "tope": tope}
    reads = 0

    if parte == "precios":
        # Historial de precios en (DESDE, corte), consulta por rango: solo se leen esos (y tope + 1 grupo).
        rows: list = []
        last = None
        while len(rows) < tope:
            q = ph.where(filter=FieldFilter("timestamp", "<", cutoff))
            if desde is not None:
                q = q.where(filter=FieldFilter("timestamp", ">", desde))
            q = q.order_by("timestamp").order_by("__name__").limit(min(500, tope - len(rows)))
            if last is not None:
                q = q.start_after(last)
            page = list(q.stream())
            reads += len(page)
            if not page:
                break
            for snap in page:
                d = snap.to_dict() or {}
                rows.append((snap.id, d, as_utc(d.get("timestamp"))))
            last = page[-1]
        # Con exactamente tope filas no se sabe si queda algo: se trata como no terminado.
        if len(rows) >= tope:
            try:
                rows, done = cut_at_tope(rows, tope)
            except ValueError as e:
                print(f"Parte no exportada: {e}")
                return 1
        else:
            done = True
        by_month = Counter(r[2].strftime("%Y-%m") if r[2] else "sin fecha" for r in rows)
        first_ts = rows[0][2].isoformat() if rows else None
        last_ts = rows[-1][2].isoformat() if rows else None
        tag = (desde or dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)).strftime("%Y%m%dT%H%M%S")
        path = os.path.join(out_dir, f"poly_price_history_old_desde_{tag}.jsonl.gz")
        ids, nbytes = _write(path, ((r[0], r[1]) for r in rows))
        restantes = cnt(ph.where(filter=FieldFilter("timestamp", "<", cutoff))
                        .where(filter=FieldFilter("timestamp", ">", rows[-1][2]))) if rows and not done else 0
        manifest["poly_price_history"] = {
            "file": os.path.basename(path), "sha256": _sha_file(path), "exported": len(ids),
            "desde_exclusivo": desde.isoformat() if desde else None, "primer_ts": first_ts,
            "ultimo_ts": last_ts, "terminado": done, "restantes_tras_esta_parte": restantes,
            "json_bytes": nbytes, "ids_sha256": ids_sha(ids), "by_month": dict(by_month)}
        print(f"poly_price_history: {len(ids)} exportados ({first_ts} → {last_ts}) · "
              f"{nbytes / 2**20:.1f} MiB de datos (JSON) · por mes {dict(sorted(by_month.items()))}")
        print(f"lecturas de documentos: {reads} (+ count) · terminado: {'sí' if done else 'no'} · "
              f"restantes antes del corte: {restantes}")
        if not done:
            print(f"SIGUIENTE DESDE: {last_ts}")
        name = f"poly_price_history_desde_{tag}"
    else:
        # Mercados cerrados (lectura de la colección entera, se exportan solo los cerrados).
        total_count = cnt(pm)
        if total_count > tope:
            print(f"poly_markets tiene {total_count} documentos, más que el TOPE {tope}: no se lee nada")
            return 1
        reasons, total_m = Counter(), 0
        closed_rows: list = []
        last = None
        while True:
            q = pm.order_by("__name__").limit(500)
            if last is not None:
                q = q.start_after(last)
            page = list(q.stream())
            reads += len(page)
            if not page:
                break
            for snap in page:
                total_m += 1
                d = snap.to_dict() or {}
                why = market_closed(d, now)
                reasons[why or "abierto/sin fecha"] += 1
                if why:
                    closed_rows.append((snap.id, d))
            last = page[-1]
        path = os.path.join(out_dir, "poly_markets_closed.jsonl.gz")
        ids, nbytes = _write(path, closed_rows)
        manifest["poly_markets"] = {
            "file": os.path.basename(path), "sha256": _sha_file(path), "exported": len(ids),
            "total_docs": total_m, "json_bytes": nbytes, "ids_sha256": ids_sha(ids), "reasons": dict(reasons)}
        print(f"poly_markets: {len(ids)} cerrados de {total_m} · {nbytes / 2**20:.1f} MiB de datos (JSON) · "
              f"{dict(reasons)} · lecturas de documentos: {reads} (+ count)")
        name = "poly_markets"

    with open(os.path.join(out_dir, f"manifest_{name}.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(ids_dir, f"{name}.ids"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(sorted(ids)) + "\n")
    print(f"Huella de ids ({name}): {ids_sha(ids)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
