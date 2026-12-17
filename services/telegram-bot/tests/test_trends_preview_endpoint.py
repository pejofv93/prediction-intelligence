"""POST /send-trends-summary?preview=true: vista previa SIN ENVIAR ni marcar el día (17-dic).
Lectura de fichas, Telegram y Firestore simulados."""
import pytest
from fastapi.testclient import TestClient

import alert_manager
import main
import shared.firestore_client
import trends_summary as ts

HEADERS = {"x-cloud-token": "test-token"}


def _ficha():
    blk = {"lines": {"o": {"line": 5.5, "p_model": 0.64}}}
    return {"home_team": "Chelsea", "away_team": "Leeds", "div": "E0", "kickoff_utc": "2026-12-18T20:00:00+00:00",
            "stats": {"corners": {"available": True, "exp_home": 6, "exp_away": 4, "exp_total": 10,
                                  "lines": {"home": blk, "away": {"lines": {}}, "total": {"lines": {}}}}}}


@pytest.fixture
def bot(monkeypatch):
    state = {"sent": [], "col": [], "windows": []}

    async def _send(text, *a, **k):
        state["sent"].append(text)
        return True

    def _read(lo, hi, avisos=None, reads=None):
        state["windows"].append((lo, hi))
        if reads is not None:
            reads.update({"match_previews": 1, "match_previews_basket": 0})
        return [_ficha()]

    def _col(name):
        state["col"].append(name)
        raise AssertionError("la vista previa no debe tocar trends_summary_sent")

    monkeypatch.setattr(alert_manager, "send_message", _send)
    monkeypatch.setattr(ts, "read_day_previews", _read)
    monkeypatch.setattr(shared.firestore_client, "col", _col)
    state["client"] = TestClient(main.app)
    return state


def test_vista_previa_no_envia_ni_escribe_y_trae_los_dos_criterios(bot):
    r = bot["client"].post("/send-trends-summary?preview=true&day=2026-12-18", headers=HEADERS)
    assert r.status_code == 200
    j = r.json()
    assert bot["sent"] == [] and bot["col"] == []
    assert j["day"] == "2026-12-18" and j["matches"] == 1 and j["live"] is False
    assert j["reads"] == {"match_previews": 1, "match_previews_basket": 0} and j["reads_total"] == 1
    assert j["actual"]["messages"] == 1 and j["actual"]["with_pills"] == 0
    assert j["nuevo"]["with_pills"] == 1 and "Chelsea más de <b>5,5</b> córners" in j["nuevo"]["texts"][0]
    lo, hi = bot["windows"][0]
    assert lo.isoformat() == "2026-12-17T23:00:00+00:00" and hi.isoformat() == "2026-12-18T23:00:00+00:00"


def test_day_sin_preview_o_mal_escrito_400(bot):
    assert bot["client"].post("/send-trends-summary?day=2026-12-18", headers=HEADERS).status_code == 400
    assert bot["client"].post("/send-trends-summary?preview=true&day=18-12", headers=HEADERS).status_code == 400
    assert bot["sent"] == [] and bot["windows"] == []
