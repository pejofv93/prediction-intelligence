"""
Tests para _check_result_by_teams y _names_match_grader.

Caso A: partido único encontrado por equipos+fecha (Galatasaray vs Aston Villa).
Caso B: dos candidatos coincidentes → no gradúa (ambigüedad).
Caso C: equipos no encontrados → None, None.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ── helpers ────────────────────────────────────────────────────────────────────

def _make_snap(doc_id: str, data: dict):
    snap = MagicMock()
    snap.id = doc_id
    snap.to_dict.return_value = data
    return snap


# ── _names_match_grader ────────────────────────────────────────────────────────

def test_names_match_exact():
    from learner.learning_engine import _names_match_grader
    assert _names_match_grader("Galatasaray", "Galatasaray") is True


def test_names_match_partial():
    from learner.learning_engine import _names_match_grader
    assert _names_match_grader("Galatasaray SK", "Galatasaray") is True
    assert _names_match_grader("Galatasaray", "Galatasaray SK") is True


def test_names_match_tilde():
    from learner.learning_engine import _names_match_grader
    assert _names_match_grader("Atlético Madrid", "Atletico Madrid") is True


def test_names_no_match():
    from learner.learning_engine import _names_match_grader
    assert _names_match_grader("Real Madrid", "Barcelona") is False


def test_names_empty():
    from learner.learning_engine import _names_match_grader
    assert _names_match_grader("", "Barcelona") is False
    assert _names_match_grader("Real Madrid", "") is False


# ── _check_result_by_teams ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_galatasaray_case_single_candidate():
    """
    Caso A: partido único.
    CL_SF_16938980 no existe en match_results pero el partido
    Galatasaray vs Aston Villa del 2026-11-24 está bajo ID 575395.
    Debe devolver (HOME_WIN, (1, 0)).
    """
    from learner.learning_engine import _check_result_by_teams

    gala_snap = _make_snap("575395", {
        "home_team": "Galatasaray",
        "away_team": "Aston Villa",
        "match_date": "2026-11-24 17:45",
        "winner": "H",
        "goals_home": 1,
        "goals_away": 0,
    })

    with patch("learner.learning_engine.col") as mock_col:
        mock_query = MagicMock()
        mock_query.where.return_value = mock_query
        mock_query.stream.return_value = [gala_snap]
        mock_col.return_value = mock_query

        actual, score = await _check_result_by_teams(
            "Galatasaray", "Aston Villa", "2026-11-24T17:45"
        )

    assert actual == "HOME_WIN"
    assert score == (1, 0)


@pytest.mark.asyncio
async def test_two_candidates_no_grade():
    """
    Caso B: dos candidatos coinciden → ambigüedad → no gradúa.
    Simula dos partidos en el mismo día con los mismos equipos (edge case).
    """
    from learner.learning_engine import _check_result_by_teams

    snap_a = _make_snap("111", {
        "home_team": "Galatasaray",
        "away_team": "Aston Villa",
        "match_date": "2026-11-24 17:45",
        "winner": "H",
        "goals_home": 1,
        "goals_away": 0,
    })
    snap_b = _make_snap("222", {
        "home_team": "Galatasaray SK",
        "away_team": "Aston Villa",
        "match_date": "2026-11-24 20:00",
        "winner": "A",
        "goals_home": 0,
        "goals_away": 1,
    })

    with patch("learner.learning_engine.col") as mock_col:
        mock_query = MagicMock()
        mock_query.where.return_value = mock_query
        mock_query.stream.return_value = [snap_a, snap_b]
        mock_col.return_value = mock_query

        actual, score = await _check_result_by_teams(
            "Galatasaray", "Aston Villa", "2026-11-24T17:45"
        )

    assert actual is None
    assert score is None


@pytest.mark.asyncio
async def test_no_match_found():
    """Caso C: ningún candidato coincide → None, None."""
    from learner.learning_engine import _check_result_by_teams

    snap = _make_snap("999", {
        "home_team": "Real Madrid",
        "away_team": "Barcelona",
        "match_date": "2026-11-24 20:00",
        "winner": "H",
        "goals_home": 2,
        "goals_away": 1,
    })

    with patch("learner.learning_engine.col") as mock_col:
        mock_query = MagicMock()
        mock_query.where.return_value = mock_query
        mock_query.stream.return_value = [snap]
        mock_col.return_value = mock_query

        actual, score = await _check_result_by_teams(
            "Galatasaray", "Aston Villa", "2026-11-24T17:45"
        )

    assert actual is None
    assert score is None


@pytest.mark.asyncio
async def test_missing_date_returns_none():
    """Sin fecha válida nunca busca en Firestore."""
    from learner.learning_engine import _check_result_by_teams

    with patch("learner.learning_engine.col") as mock_col:
        actual, score = await _check_result_by_teams("Galatasaray", "Aston Villa", "")

    mock_col.assert_not_called()
    assert actual is None
    assert score is None
