"""model_weights/current se lee una vez cada 10 min, no por partido (11-dic, Firestore a cuota gratis)."""
import analyzers.value_bet_engine as vbe


class _Snap:
    def __init__(self, d):
        self.exists, self._d = d is not None, d

    def to_dict(self):
        return self._d


def test_pesos_y_version_comparten_una_lectura(monkeypatch):
    reads = []
    doc = {"weights": dict(vbe.DEFAULT_WEIGHTS), "version": 7}

    class Ref:
        def get(self):
            reads.append(1)
            return _Snap(doc)

    class Col:
        def document(self, name):
            assert name == "current"
            return Ref()
    monkeypatch.setattr(vbe, "col", lambda name: Col())
    vbe._WEIGHTS_DOC_CACHE.clear()
    clock = [1000.0]
    monkeypatch.setattr(vbe._time_mod, "monotonic", lambda: clock[0])
    for _ in range(50):
        assert vbe.load_weights() == doc["weights"] and vbe._get_weights_version() == 7
    assert len(reads) == 1
    clock[0] += vbe._WEIGHTS_DOC_TTL + 1                   # pasados 10 min, se vuelve a leer
    assert vbe._get_weights_version() == 7 and len(reads) == 2
    vbe._WEIGHTS_DOC_CACHE.clear()


def test_un_fallo_no_se_guarda(monkeypatch):
    calls = []

    class Ref:
        def get(self):
            calls.append(1)
            raise RuntimeError("caída")

    monkeypatch.setattr(vbe, "col", lambda name: type("C", (), {"document": lambda self, n: Ref()})())
    vbe._WEIGHTS_DOC_CACHE.clear()
    assert vbe.load_weights() == dict(vbe.DEFAULT_WEIGHTS) and vbe._get_weights_version() == 0
    assert len(calls) == 2 and not vbe._WEIGHTS_DOC_CACHE
