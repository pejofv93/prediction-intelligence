"""firestore_index_exempt: nunca exime un campo consultado; lectura del estado de un campo."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
import firestore_index_exempt as fie  # noqa: E402


def test_ningun_campo_exento_se_consulta():
    fie.check_lists()
    for fields in fie.EXEMPT.values():
        assert not set(fields) & fie.QUERIED


def test_check_lists_se_niega(monkeypatch):
    monkeypatch.setitem(fie.EXEMPT, "x", ["match_date"])
    try:
        fie.check_lists()
        raise AssertionError("debía negarse")
    except SystemExit as e:
        assert "match_date" in str(e)


def test_estado(monkeypatch):
    answers = {
        "a": {"indexConfig": {"usesAncestorConfig": True, "indexes": [{"queryScope": "COLLECTION"}]}},
        "b": {"indexConfig": {}},
        "c": {"error": {"code": 404}},
        "d": {"error": {"code": 403}},
    }
    monkeypatch.setattr(fie, "_req", lambda m, url, body=None: answers[url.rsplit("/", 1)[1]])
    assert [fie.state("x", f) for f in "abcd"] == ["indexado", "exento", "indexado", "error 403"]
