"""run_enrichment con el índice enrich_index/current (30-dic): mismas decisiones que leyendo cada
documento de enriched_matches, sin leerlo cuando el partido está en el índice."""
import asyncio
from datetime import datetime, timedelta, timezone

import enrichers.data_enricher as de

NOW = datetime.now(timezone.utc)
DAY = (NOW + timedelta(days=1)).date().isoformat()
V = de._ENRICH_SCHEMA_VERSION


class _Snap:
    def __init__(self, i, d):
        self.id, self._d, self.exists = i, d, d is not None

    def to_dict(self):
        return dict(self._d or {})


def _fake(monkeypatch, upcoming, enriched, index):
    reads = {"enriched": 0}
    store = {"index": index}

    class Doc:
        def __init__(self, coll, i):
            self.coll, self.i = coll, i

        def get(self):
            if self.coll == de.INDEX_COLL:
                return _Snap(self.i, {"matches": store["index"]} if store["index"] is not None else None)
            reads["enriched"] += 1
            return _Snap(self.i, enriched.get(self.i))

        def set(self, d):
            if self.coll == de.INDEX_COLL:
                store["index"] = d["matches"]
            else:
                enriched[self.i] = d

    class Q:
        def __init__(self, coll, status=None):
            self.coll, self.status = coll, status

        def where(self, filter=None):
            return Q(self.coll, filter.value if filter is not None else None)

        def stream(self):
            return iter([_Snap(m["match_id"], m) for m in upcoming if m["status"] == self.status])

        def document(self, i):
            return Doc(self.coll, i)

    monkeypatch.setattr(de, "col", lambda name: Q(name))
    done = []

    async def fake_enrich(match):
        mid = match["match_id"]
        done.append(mid)
        d = {"enriched_at": datetime.now(timezone.utc), "schema_version": V, "data_quality": "full"}
        enriched[mid] = d
        de._index_note(mid, d)
        return d
    monkeypatch.setattr(de, "enrich_match", fake_enrich)
    return reads, store, done


def test_indice_evita_leer_documentos_y_decide_igual(monkeypatch):
    up = [{"match_id": f"m{i}", "status": "SCHEDULED" if i % 2 else "TIMED", "match_date": DAY} for i in range(4)]
    fresh = {"enriched_at": NOW - timedelta(hours=1), "schema_version": V, "data_quality": "full"}
    old = {"enriched_at": NOW - timedelta(hours=7), "schema_version": V, "data_quality": "full"}
    enriched = {"m0": fresh, "m1": old, "m2": fresh}           # m3 sin enriquecer
    # Pasada 1: sin índice → lee los 4 documentos; enriquece m1 (viejo) y m3 (no existe).
    reads, store, done = _fake(monkeypatch, up, enriched, None)
    assert asyncio.run(de.run_enrichment()) == 2
    assert sorted(done) == ["m1", "m3"] and reads["enriched"] == 4
    assert set(store["index"]) == {"m0", "m1", "m2", "m3"}
    # Pasada 2: todo en el índice y fresco → 0 lecturas de enriched_matches, nada que enriquecer.
    reads2, store2, done2 = _fake(monkeypatch, up, enriched, store["index"])
    assert asyncio.run(de.run_enrichment()) == 0
    assert done2 == [] and reads2["enriched"] == 0
    # Pasada 3: m2 envejece en el índice → se re-enriquece sin leer su documento; un partido nuevo sí se lee.
    idx = dict(store2["index"])
    idx["m2"] = {**idx["m2"], "enriched_at": (NOW - timedelta(hours=8)).isoformat()}
    up3 = up + [{"match_id": "m9", "status": "TIMED", "match_date": DAY}]
    reads3, store3, done3 = _fake(monkeypatch, up3, enriched, idx)
    asyncio.run(de.run_enrichment())
    assert sorted(done3) == ["m2", "m9"] and reads3["enriched"] == 1
    assert "m9" in store3["index"]


def test_esquema_antiguo_y_parcial_como_antes():
    st = NOW - timedelta(hours=6)
    assert de._needs_enrich({"enriched_at": NOW.isoformat(), "schema_version": V - 1}, NOW, st)
    part = {"enriched_at": (NOW - timedelta(hours=10)).isoformat(), "schema_version": V, "data_quality": "partial"}
    assert not de._needs_enrich(part, NOW, st)                  # parcial: espera 24 h, no 6
    assert de._needs_enrich({**part, "enriched_at": (NOW - timedelta(hours=25)).isoformat()}, NOW, st)
    assert de._needs_enrich({"schema_version": V}, NOW, st)
