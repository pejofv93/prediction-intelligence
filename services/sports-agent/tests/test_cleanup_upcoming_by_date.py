"""_cleanup_stale_upcoming lee solo candidatos por fecha (13-dic, cuota gratis de Firestore) y borra lo
mismo que antes: estados de la lista, match_date (texto o fecha) más de 48 h atrás."""
import asyncio
from datetime import datetime, timedelta, timezone


class _Snap:
    def __init__(self, i, d):
        self.id, self._d, self.reference = i, d, i

    def to_dict(self):
        return dict(self._d)


class _Q:
    def __init__(self, docs, reads):
        self.docs, self.reads = docs, reads

    def where(self, filter=None):
        v = filter.value

        def lt(x):           # Firestore: un rango solo casa con valores de su mismo tipo
            return type(x) is type(v) and x < v
        return _Q([d for d in self.docs if lt(d._d.get(filter.field_path))], self.reads)

    def stream(self):
        self.reads.append(len(self.docs))
        return iter(self.docs)


class _Batch:
    def __init__(self, deleted):
        self.deleted = deleted

    def delete(self, ref):
        self.deleted.append(ref)

    def commit(self):
        pass


def test_borra_lo_mismo_leyendo_solo_candidatos(monkeypatch):
    import shared.firestore_client as fc
    import main
    now = datetime.now(timezone.utc)
    old, new = now - timedelta(days=5), now + timedelta(days=1)
    docs = [
        _Snap("f_old_txt", {"status": "FINISHED", "match_date": old.isoformat().replace("+00:00", "Z")}),
        _Snap("s_old_ts", {"status": "SCHEDULED", "match_date": old}),
        _Snap("t_old", {"status": "settled", "match_date": old.date().isoformat()}),
        _Snap("p_old", {"status": "POSTPONED", "match_date": old.isoformat()}),          # estado fuera: se queda
        _Snap("s_new", {"status": "SCHEDULED", "match_date": new.isoformat()}),
        _Snap("s_30h", {"status": "TIMED", "match_date": (now - timedelta(hours=30)).isoformat()}),  # <48 h
        _Snap("no_date", {"status": "FINISHED"}),
    ]
    reads, deleted = [], []
    monkeypatch.setattr(fc, "col", lambda name: _Q(docs, reads))
    monkeypatch.setattr(fc, "get_client", lambda: type("C", (), {"batch": lambda self: _Batch(deleted)})())
    n = asyncio.run(main._cleanup_stale_upcoming())
    assert sorted(deleted) == ["f_old_txt", "s_old_ts", "t_old"] and n == 3
    assert sum(reads) < len(docs)                    # no lee los de fecha futura ni los sin fecha
