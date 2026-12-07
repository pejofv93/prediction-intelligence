"""Bloque de fútbol del semanal: "Enviadas" (sports_sent graduadas) arriba y el modelo completo aparte."""
from datetime import datetime, timezone

import weekly_football as wf
from shared.report_generator import generate_weekly_report

S, E = datetime(2026, 11, 30, tzinfo=timezone.utc), datetime(2026, 12, 7, tzinfo=timezone.utc)
G = datetime(2026, 12, 2, tzinfo=timezone.utc)


def _a(res, odds=2.0, sport="football", league="PD", graded=G, typ="sports_sent"):
    return {"type": typ, "sport": sport, "league": league, "result": res, "odds": odds, "graded_at": graded}


def test_solo_futbol_enviado_y_graduado_en_la_semana():
    docs = [_a("win", 2.5), _a("loss"), _a("push"), _a("win", sport="basketball", league="NBA"),
            _a("loss", typ="sports_shadow"), _a("win", graded=datetime(2026, 12, 7, tzinfo=timezone.utc)),
            _a(None)]
    m = wf.sent_week(docs, S, E)
    assert (m["n"], m["wins"], m["losses"], m["pushes"], m["pnl"]) == (2, 1, 1, 1, 0.5)
    assert wf.sent_line(m) == "Enviadas: 2 · acierto 50% (✅ 1 | ❌ 1, 1 nulas) · ROI +25.0% (1u por envío)"


def test_sin_envios_lo_dice():
    assert wf.sent_line(wf.sent_week([], S, E)) == "Enviadas: 0 graduadas esta semana"


def test_reescribe_el_bloque_y_rotula_mejor_peor():
    stats = {"week": "2026-W49", "predictions_total": 13, "predictions_correct": 7, "accuracy": 7 / 13, "roi_sports_week": 0.41,
             "n_sports_week": 18, "best_match": "A vs B (1X2: A)", "best_edge": 0.1,
             "worst_match": "C vs D (1X2: D)", "worst_edge": 0.05}
    txt = wf.rewrite(generate_weekly_report(stats, {}, {}), wf.sent_week([_a("loss")], S, E))
    lines = txt.split("\n")
    i = lines.index("Enviadas: 1 · acierto 0% (✅ 0 | ❌ 1) · ROI -100.0% (1u por envío)")
    assert lines[i + 1] == "Modelo completo (incluida sombra):"
    assert lines[i + 2].startswith("  Resueltas (fútbol, enviadas o no): 13 | ✅ 7 | ❌ 6")
    assert lines[i + 3] == "  Win rate: 54% | ROI semana (operaciones virtuales): +41.0% (18 cerradas)"
    assert "Mejor señal enviada: A vs B (1X2: A)" in txt and "Peor señal enviada: C vs D (1X2: D)" in txt
    assert "\nMejor señal: " not in txt and "\nPeor señal: " not in txt


def test_sin_la_linea_esperada_no_toca_nada():
    assert wf.rewrite("otro texto", wf.sent_week([], S, E)) == "otro texto"
