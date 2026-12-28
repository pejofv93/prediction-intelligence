"""
services/sports-agent/analyzers/match_preview_docs_cache.py

Copia comprimida, en Firestore, de las colecciones grandes que leen las fichas en cada pasada
(17-dic-2026, cuota gratis de Firestore: 50.000 lecturas al día). Firestore cobra por documento, no
por tamaño: miles de documentos de hl_match_players / hl_team_stats caben, reducidos a lo que usan las
fichas y comprimidos, en 1-4 documentos de menos de 1 MiB.

Carga incremental (load):
  1. Lee la copia: match_previews_cache/{nombre} (estado) + {nombre}_{i} (trozos). 1 + n lecturas.
  2. Lee SOLO los documentos escritos desde la última copia: loaded_at >= corte (el cargador de
     Highlightly, collectors/highlightly_loader.FirestoreStore, pone loaded_at en cada escritura de
     hl_match_players, hl_uefa_match_players, hl_team_stats y hlb_games; euroleague_boxscores y nba_espn
     en eur_games y nba_games; trend_grader en trend_accuracy_log). Consulta de un solo campo: índice
     automático, sin índice compuesto. Los que cumplen el filtro de la fuente entran (o se sustituyen);
     los que ya no lo cumplen salen.
  3. Comprueba con un recuento (count(), ~1 lectura por cada 1.000 documentos) que la copia tiene los
     mismos documentos que Firestore con el filtro de la fuente. Si no (documentos escritos sin
     loaded_at, borrados...), recarga completa.
  Recarga completa también si no hay copia, si cambia la versión o el filtro (p. ej. temporadas), si un
  trozo no cuadra con el estado, o si la copia completa tiene más de FULL_EVERY (por si algo se
  reescribió sin loaded_at).
  La copia nueva se guarda solo si cambió algo y save=True (en dry-run no se escribe nada).

Memoria: la copia descomprimida es menor que los documentos que se leían antes (solo los campos que
usan las fichas); el texto comprimido y el JSON se sueltan antes de devolver.
"""
import json
import logging
import zlib
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

CACHE_COLL = "match_previews_cache"
VERSION = 1
STAMP = "loaded_at"                 # campo que pone el cargador en cada escritura
# Recarga completa de seguridad. 28-dic: de 7 a 28 días (cuota gratis de Firestore; cada recarga semanal
# eran 1.000-4.000 lecturas de golpe, p. ej. 4.090 de hl_match_players el 27-dic). Todas las fuentes tienen
# un único escritor que pone loaded_at, y el recuento de cada pasada detecta altas y bajas.
FULL_EVERY = timedelta(days=28)
CUT_MARGIN = timedelta(minutes=30)  # escrituras en curso mientras se leía
CHUNK_BYTES = 900_000               # bytes comprimidos por trozo (límite de Firestore: 1 MiB por doc)
CHANGED_MAX = 5_000                 # más cambios que esto desde la última copia → recarga completa


def stamp_now() -> str:
    """Valor de loaded_at: texto ISO en UTC con formato fijo (se compara como texto)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def full_every(name: str) -> timedelta:
    """FULL_EVERY + 0-95 h según el nombre: las recargas semanales de las distintas copias caen en días
    distintos (todas se crean el mismo día) y no suman ~8.000 lecturas de golpe."""
    return FULL_EVERY + timedelta(hours=zlib.crc32(name.encode()) % 96)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Source:
    """Qué se copia: colección, filtro (lista de (campo, op, valor) con op '==' o 'in', el mismo para
    la lectura completa y el recuento; lista vacía = la colección entera) y la reducción de cada
    documento a lo que usan las fichas."""

    def __init__(self, name: str, coll: str, where: list, project: Callable[[dict], object], tag: str = ""):
        self.name, self.coll, self.where, self.project, self.tag = name, coll, list(where), project, tag

    @property
    def key(self) -> str:
        """Si cambia, recarga completa. tag: versión de la reducción (p. ej. los campos que se guardan), para
        que añadir un campo recargue; vacío en las fuentes del 17-dic (su clave no cambia)."""
        base = [VERSION, self.coll, [[f, op, v] for f, op, v in self.where]]
        return json.dumps(base + ([self.tag] if self.tag else []), sort_keys=True)

    def keep(self, d: dict) -> bool:
        for f, op, v in self.where:
            x = d.get(f)
            if op == "==" and x != v:
                return False
            if op == "in" and x not in v:
                return False
        return True


# ── Firestore ──────────────────────────────────────────────────────────────────

class FirestoreIO:
    def get_meta(self, name: str) -> Optional[dict]:
        from shared.firestore_client import col
        snap = col(CACHE_COLL).document(name).get()
        return snap.to_dict() if snap.exists else None

    def get_chunks(self, name: str, n: int) -> list[dict]:
        from shared.firestore_client import col, get_client
        refs = [col(CACHE_COLL).document(f"{name}_{i}") for i in range(n)]
        by_id = {s.id: (s.to_dict() or {}) for s in get_client().get_all(refs) if s.exists}
        return [by_id.get(f"{name}_{i}") or {} for i in range(n)]

    def put(self, name: str, meta: dict, chunks: list[bytes], old_n: int) -> None:
        from shared.firestore_client import col, get_client
        batch = get_client().batch()
        for i, z in enumerate(chunks):
            batch.set(col(CACHE_COLL).document(f"{name}_{i}"), {"build": meta["build"], "i": i, "z": z})
        for i in range(len(chunks), old_n):                 # trozos sobrantes de una copia mayor
            batch.delete(col(CACHE_COLL).document(f"{name}_{i}"))
        batch.set(col(CACHE_COLL).document(name), meta)
        batch.commit()

    def full_read(self, src: Source) -> Iterable[tuple]:
        from shared.firestore_client import iter_all
        try:
            for s in iter_all(src.coll, where=src.where):
                yield s.id, (s.to_dict() or {})
        except Exception as exc:
            if len(src.where) < 2:          # sin filtro compuesto que simplificar: el error sube
                raise
            # Como read_seasons: si Firestore rechaza el filtro compuesto, el primero solo y se filtra aquí.
            logger.warning("docs_cache %s: filtro rechazado (%s); se lee con el primero", src.name,
                           type(exc).__name__)
            for s in iter_all(src.coll, where=src.where[0]):
                d = s.to_dict() or {}
                if src.keep(d):
                    yield s.id, d

    def changed_since(self, coll: str, cut: str, limit: int) -> list[tuple]:
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = col(coll).where(filter=FieldFilter(STAMP, ">=", cut)).limit(limit)
        return [(s.id, s.to_dict() or {}) for s in q.stream()]

    def count(self, src: Source) -> int:
        from google.cloud.firestore_v1.base_query import FieldFilter
        from shared.firestore_client import col
        q = col(src.coll)
        for f, op, v in src.where:
            q = q.where(filter=FieldFilter(f, op, v))
        return int(q.count().get()[0][0].value)


# ── Copia ──────────────────────────────────────────────────────────────────────

_ENC_BUF = 1 << 16


def encode(docs: dict) -> list[bytes]:
    """JSON comprimido, troceado. El JSON se genera y comprime por partes (iterencode + compressobj): en
    memoria nunca está el texto entero, solo el comprimido (mismo formato que zlib.compress del JSON)."""
    co = zlib.compressobj(6)
    out, buf, size = [], [], 0
    for piece in json.JSONEncoder(separators=(",", ":"), default=str).iterencode(docs):
        buf.append(piece)
        size += len(piece)
        if size >= _ENC_BUF:
            out.append(co.compress("".join(buf).encode()))
            buf, size = [], 0
    out.append(co.compress("".join(buf).encode()))
    out.append(co.flush())
    z = b"".join(out)
    del out
    return [z[k:k + CHUNK_BYTES] for k in range(0, len(z), CHUNK_BYTES)] or [b""]


def decode(chunks: list[dict], build: str) -> Optional[dict]:
    """Une los trozos; None si alguno falta o es de otra copia (escritura a medias)."""
    if any(c.get("build") != build or c.get("z") is None for c in chunks):
        return None
    raw = zlib.decompress(b"".join(bytes(c["z"]) for c in chunks))
    txt = raw.decode()
    del raw                          # el texto y los bytes no a la vez mientras se construyen los dicts
    return json.loads(txt)


def load(src: Source, now: datetime, save: bool = False, io=None) -> tuple[dict, dict]:
    """({id de documento: documento reducido}, info para el log). Ver el docstring del módulo.
    now: inicio de la pasada (antes de leer nada); el corte de la copia nueva es now − CUT_MARGIN."""
    io = io or FirestoreIO()
    info: dict = {"fuente": src.name, "modo": None, "leidos": 0}
    meta = None
    try:
        meta = io.get_meta(src.name)
    except Exception:
        logger.warning("docs_cache %s: estado no disponible", src.name, exc_info=True)
    docs = None
    if meta and meta.get("key") == src.key and meta.get("full_at") and meta.get("cut"):
        try:
            full_at = datetime.fromisoformat(str(meta["full_at"]).replace("Z", "+00:00"))
            if now - full_at < full_every(src.name):
                docs = decode(io.get_chunks(src.name, int(meta["n"])), meta["build"])
                info["leidos"] += 1 + int(meta["n"])
                if docs is None:
                    info["motivo"] = "copia incoherente"
            else:
                info["motivo"] = "recarga semanal"
        except Exception:
            logger.warning("docs_cache %s: copia ilegible", src.name, exc_info=True)
            docs = None
    elif meta:
        info["motivo"] = "versión o filtro distintos"
    else:
        info["motivo"] = "sin copia"

    dirty = False
    full_at = meta.get("full_at") if meta else None
    if docs is not None:
        try:
            changed = io.changed_since(src.coll, meta["cut"], CHANGED_MAX)
            info["leidos"] += len(changed)
            info["cambiados"] = len(changed)
            if len(changed) >= CHANGED_MAX:
                raise RuntimeError("demasiados cambios")
            # Con cambios (aunque sean de otro grupo de la colección) se guarda la copia para avanzar el
            # corte: si no, la siguiente pasada volvería a leerlos.
            dirty = bool(changed)
            for doc_id, d in changed:
                if src.keep(d):
                    docs[doc_id] = src.project(d)
                    dirty = True
                elif docs.pop(doc_id, None) is not None:
                    dirty = True
            try:
                n_fs = io.count(src)
                info["leidos"] += max(1, -(-n_fs // 1000))
            except Exception as exc:
                # Sin recuento se da por buena la lectura incremental (la recarga semanal cubre el resto).
                logger.warning("docs_cache %s: recuento no disponible (%s)", src.name, type(exc).__name__)
                info["recuento"] = "no disponible"
                n_fs = len(docs)
            if n_fs != len(docs):
                info["motivo"] = f"recuento distinto ({n_fs} en Firestore, {len(docs)} en la copia)"
                docs = None
            else:
                info["modo"] = "incremental"
        except Exception as exc:
            logger.warning("docs_cache %s: lectura incremental fallida (%s); recarga completa", src.name,
                           type(exc).__name__)
            info["motivo"] = f"incremental fallida ({type(exc).__name__})"
            docs = None

    if docs is None:
        docs = {}
        for doc_id, d in io.full_read(src):
            docs[doc_id] = src.project(d)
        info["leidos"] += len(docs)
        info["modo"] = "completa"
        full_at, dirty = _fmt(now), True

    info["documentos"] = len(docs)
    if dirty and save:
        try:
            chunks = encode(docs)
            new_meta = {"key": src.key, "version": VERSION, "coll": src.coll, "n": len(chunks),
                        "build": f"{_fmt(now)}_{len(docs)}", "cut": _fmt(now - CUT_MARGIN),
                        "full_at": full_at, "saved_at": _fmt(now), "docs": len(docs),
                        "bytes": sum(len(c) for c in chunks)}
            io.put(src.name, new_meta, chunks, int((meta or {}).get("n") or 0))
            info["guardada"] = {"trozos": len(chunks), "bytes": new_meta["bytes"]}
        except Exception:
            logger.warning("docs_cache %s: no se pudo guardar la copia", src.name, exc_info=True)
    logger.info("docs_cache %s", info)
    return docs, info


# ── Reducciones ───────────────────────────────────────────────────────────────

_OPTIONAL = ("assists", "yellows", "reds", "fouls_committed", "fouls_drawn", "saves")


def project_box(d: dict) -> list:
    """Doc de hl_match_players / hl_uefa_match_players → lo que usan games_from_docs y
    lineups_from_docs: [match_id, div, season, date, fields_version, equipos], equipo = [side, team_id,
    team, filas], fila = [player_id, name, position, is_substitute, minutes, shots_total,
    shots_on_target, goals, y después assists, yellows, reds, fouls_committed, fouls_drawn, saves, cada uno
    None si el doc no lo trae (row_stats distingue «no hay dato» de 0)]. Fuera los que no jugaron.
    Equipo con fields_present (colector desde el 18-dic): 5.º elemento con la lista; sin ella, 4
    elementos como antes (las copias guardadas antes siguen leyéndose; player_preview.side_absent
    infiere el lado ausente por ceros)."""
    teams = []
    for t in d.get("teams") or []:
        rows = []
        for p in t.get("players") or []:
            if not p.get("player_id") or int(p.get("minutes") or 0) <= 0:
                continue
            rows.append([p["player_id"], p.get("name"), p.get("position"), bool(p.get("is_substitute")),
                         int(p["minutes"]), int(p.get("shots_total") or 0), int(p.get("shots_on_target") or 0),
                         int(p.get("goals") or 0)]
                        + [int(p.get(f) or 0) if f in p else None for f in _OPTIONAL])
        team = [t.get("side"), t.get("team_id"), t.get("team"), rows]
        if t.get("fields_present") is not None:
            team.append(list(t["fields_present"]))
        teams.append(team)
    return [d.get("match_id"), d.get("div"), d.get("season"), d.get("date"), d.get("fields_version"), teams]


def unproject_box(c: list) -> dict:
    """Inversa de project_box, con los nombres de campo del documento original."""
    mid, div, season, day, fv, teams = c
    out_teams = []
    for team in teams:
        side, tid, tname, rows = team[:4]
        players = []
        for row in rows:
            pid, name, pos, sub, mins, shots, sot, goals = row[:8]
            p = {"player_id": pid, "name": name, "position": pos, "is_substitute": sub, "minutes": mins,
                 "shots_total": shots, "shots_on_target": sot, "goals": goals}
            p.update({f: v for f, v in zip(_OPTIONAL, row[8:]) if v is not None})
            players.append(p)
        t = {"side": side, "team_id": tid, "team": tname, "players": players}
        if len(team) > 4:
            t["fields_present"] = team[4]
        out_teams.append(t)
    return {"match_id": mid, "div": div, "season": season, "date": day, "fields_version": fv, "teams": out_teams}


TEAM_STATS_FIELDS = ("match_id", "group", "comp", "league_id", "season", "date", "finished", "status",
                     "goals_home", "goals_away", "home_team_id", "away_team_id", "home_team", "away_team",
                     "stats")


def project_fields(fields: tuple) -> Callable[[dict], dict]:
    def project(d: dict) -> dict:
        return {f: d[f] for f in fields if f in d}
    return project
