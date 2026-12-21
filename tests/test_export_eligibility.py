import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from data.db import Base, Fight, Fighter, ModelPrediction, OddsSnapshot
from scripts.export_best_bets import get_bets

DAY = date(2026, 12, 7)
PAST = date(2026, 12, 1)
FUTURE = date(2026, 12, 8)
SAME_TIME = datetime(2026, 12, 7, 10)


@pytest.fixture
def board():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        a, b = Fighter(name="First"), Fighter(name="Second")
        session.add_all([a, b])
        session.flush()
        upcoming = Fight(fighter_a_id=a.id, fighter_b_id=b.id,
                         fight_date=FUTURE, is_upcoming=True)
        session.add(upcoming)
        session.flush()
        session.add(OddsSnapshot(fight_id=upcoming.id, fighter_name=a.name,
                                 american_odds=250, snapshot_time=SAME_TIME))
        yield session, a, b, upcoming
    engine.dispose()


def prior(session, a, b, at=PAST):
    session.add(Fight(fighter_a_id=a.id, fighter_b_id=b.id, fight_date=at,
                      is_upcoming=False, result="A"))


def prediction(session, fight, version, p):
    session.add(ModelPrediction(fight_id=fight.id, model_version=version,
                                fighter_a_name="First", fighter_b_name="Second",
                                predicted_at=SAME_TIME, fighter_a_win_prob=p))


def test_unsupported_bout_is_not_promoted_even_with_two_cached_models(board):
    s, a, b, fight = board
    prior(s, a, b, at=FUTURE)  # Same-day results must not count.
    prediction(s, fight, "logistic_v1", 0.50004)
    prediction(s, fight, "xgboost_v1", 0.74132)
    audit = []
    assert get_bets(s, today=DAY, approved_model="xgboost_v1", audit=audit) == []
    assert audit[0]["status"] == "missing_prior_results"
    assert audit[0]["models"] == {"logistic_v1": 0.50004, "xgboost_v1": 0.74132}
    assert s.query(OddsSnapshot).count() == 1


def test_production_holds_unvalidated_predictions_even_with_history(board):
    s, a, b, fight = board
    prior(s, a, b)
    prediction(s, fight, "xgboost_v1", 0.80)
    audit = []
    assert get_bets(s, today=DAY, audit=audit) == []
    assert audit[0]["status"] == "no_validated_model"


def test_explicit_model_wins_timestamp_tie_and_records_provenance(board):
    s, a, b, fight = board
    prior(s, a, b)
    prediction(s, fight, "tested_v2", 0.67)
    prediction(s, fight, "tested_v2", 0.70)
    prediction(s, fight, "other_v2", 0.90)
    [row] = get_bets(s, today=DAY, approved_model="tested_v2")
    assert row["model_version"] == "tested_v2"
    assert row["confidence"] == 0.70


@pytest.mark.parametrize("probability, status", [
    (0.50004, "neutral_prediction"), (None, "invalid_probability"),
    (1.5, "invalid_probability"), (float("inf"), "invalid_probability"),
])
def test_rejects_neutral_and_invalid_predictions(board, probability, status):
    s, a, b, fight = board
    prior(s, a, b)
    prediction(s, fight, "tested_v2", probability)
    audit = []
    assert get_bets(s, today=DAY, approved_model="tested_v2", audit=audit) == []
    assert audit[0]["status"] == status


def test_never_falls_back_to_another_model_or_elo(board):
    s, a, b, fight = board
    prior(s, a, b)
    a.elo_rating = 1900
    prediction(s, fight, "other_v2", 0.90)
    audit = []
    assert get_bets(s, today=DAY, approved_model="missing_v2", audit=audit) == []
    assert audit[0]["status"] == "missing_approved_prediction"


def test_export_reports_release_hold_independently_of_missing_history(board, monkeypatch, tmp_path):
    from contextlib import nullcontext
    from scripts import export_best_bets as exporter

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 12, tzinfo=tz)

    s, a, b, fight = board
    prediction(s, fight, "xgboost_v1", 0.80)
    output = tmp_path / "best_bets_today.json"
    monkeypatch.setattr(exporter, "datetime", FixedDatetime)
    monkeypatch.setattr(exporter, "SessionLocal", lambda: nullcontext(s))
    monkeypatch.setattr(exporter, "OUT_PATH", output)

    exporter.main()

    payload = json.loads(output.read_text())
    assert payload["meta"]["status"] == "release_hold"
    assert payload["meta"]["model_version"] is None
    assert payload["meta"]["release_blockers"] == ["no_validated_model"]
    assert payload["meta"]["audit"] == {"missing_prior_results": 1}
    assert payload["bets"] == []
