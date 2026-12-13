"""Fichas de liga: jugadores reutilizados si hl_match_players no cambia (13-dic, cuota gratis)."""
from datetime import datetime, timedelta, timezone

import analyzers.match_preview_store as st

NOW = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)


def _state(counts, hours_ago=10):
    return {"pp": {"counts": counts, "loaded_at": (NOW - timedelta(hours=hours_ago)).isoformat()}}


def test_reutiliza_solo_si_no_cambia_y_es_reciente():
    assert st.pp_reusable(_state({"SP1": 500, "E0": 480}), {"SP1": 500}, NOW)
    assert not st.pp_reusable(_state({"SP1": 500}), {"SP1": 501}, NOW)           # partido nuevo
    assert not st.pp_reusable(_state({"SP1": 500}), {"SP1": 500, "D1": 300}, NOW)  # liga sin recuento previo
    assert not st.pp_reusable(_state({"SP1": 500}, hours_ago=21), {"SP1": 500}, NOW)
    assert not st.pp_reusable({}, {"SP1": 500}, NOW)
    assert not st.pp_reusable(_state({"SP1": 500}), None, NOW)
    assert not st.pp_reusable({"pp": {"counts": {"SP1": 1}, "loaded_at": "basura"}}, {"SP1": 1}, NOW)
