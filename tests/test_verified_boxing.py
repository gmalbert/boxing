from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from data.db import Base, Fight, Fighter, ModelPrediction, OddsSnapshot
from data import verified_boxing
from scripts import fetch_historical_data as ingest


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def add_fighter(session, name, key, **kwargs):
    row = Fighter(name=name, external_id=key, **kwargs)
    session.add(row)
    session.flush()
    return row


def test_repairs_existing_bout_and_preserves_prices_and_history(session):
    canonical = add_fighter(session, "Josh Padley", "scraped_josh_padley")
    alias = add_fighter(session, "Joshua Padley", "seed_joshua_padley")
    opponent = add_fighter(session, "Moussa Gholam", "seed_moussa_gholam")
    prior = Fight(external_id="historical", fighter_a_id=canonical.id,
                  fighter_b_id=opponent.id, result="A", fight_date=date(2020, 1, 1))
    upcoming = Fight(external_id="odds_event", fighter_a_id=opponent.id,
                     fighter_b_id=alias.id, fight_date=date(2027, 12, 12), is_upcoming=True)
    session.add_all([prior, upcoming])
    session.flush()
    snap = OddsSnapshot(fight_id=upcoming.id, fighter_name="Joshua Padley", american_odds=-115)
    session.add_all([snap, ModelPrediction(fight_id=upcoming.id, fighter_a_win_prob=0.5)])
    session.commit()
    assert verified_boxing.reconcile_aliases(session) == 1
    assert verified_boxing.reconcile_aliases(session) == 0
    assert upcoming.fighter_b_id == canonical.id
    assert prior.fighter_a_id == canonical.id
    assert snap.fight_id == upcoming.id and snap.american_odds == -115
    assert snap.fighter_name == "Josh Padley"
    assert session.query(ModelPrediction).count() == 0
    assert ingest._get_or_create_fighter(session, "  JOSHUA  PADLEY ").id == canonical.id


def test_similar_names_are_not_merged(session):
    danny = ingest._get_or_create_fighter(session, "Danny Garcia")
    daniel = ingest._get_or_create_fighter(session, "Daniel Garcia")
    assert daniel.id != danny.id
    assert verified_boxing.canonical_outcome("Danny Garcia", (daniel, daniel)) is None


def test_unsafe_placeholder_rolls_back(session):
    canonical = add_fighter(session, "Josh Padley", "scraped_josh_padley")
    alias = add_fighter(session, "Joshua Padley", "seed_joshua_padley", reach_cm=170)
    session.commit()
    with pytest.raises(ValueError, match="enriched"):
        ingest.apply_verified_history(session)
    assert session.query(Fighter).count() == 2
    assert {f.id for f in session.query(Fighter)} == {canonical.id, alias.id}


def test_backfill_is_idempotent_and_handles_reversed_sides(session):
    # A completed fight from another provider is retained, not reinserted.
    xu = ingest._get_or_create_fighter(session, "Xu Can")
    wood = ingest._get_or_create_fighter(session, "Leigh Wood")
    match = Fight(external_id="br_example", fighter_a_id=xu.id, fighter_b_id=wood.id,
                  fight_date=date(2021, 7, 31), result="B", method="TKO")
    session.add(match)
    session.commit()
    assert ingest.apply_verified_history(session) == (0, len(verified_boxing.BOUTS) - 1)
    assert ingest.apply_verified_history(session) == (0, 0)
    assert session.query(Fight).count() == len(verified_boxing.BOUTS)
    assert match.result == "B" and match.external_id == "br_example"
    assert xu.name == "Can Xu"


def test_backfill_refuses_conflicting_results(session):
    xu = ingest._get_or_create_fighter(session, "Can Xu")
    wood = ingest._get_or_create_fighter(session, "Leigh Wood")
    session.add(Fight(external_id="br_example", fighter_a_id=xu.id, fighter_b_id=wood.id,
                      fight_date=date(2021, 7, 31), result="A"))
    session.commit()
    with pytest.raises(ValueError, match="Conflicting result"):
        ingest.apply_verified_history(session)
    assert session.query(Fight).count() == 1
    assert session.query(Fighter).count() == 2


def test_daily_entry_point_reconciles_before_fetching_alias_odds(session, monkeypatch):
    canonical = add_fighter(session, "Josh Padley", "scraped_josh_padley")
    canonical_id = canonical.id
    add_fighter(session, "Joshua Padley", "seed_joshua_padley")
    session.commit()
    monkeypatch.setattr(ingest, "get_session", lambda: session)
    monkeypatch.setattr(ingest, "ODDS_API_KEY", "test-only")
    events = [{
        "id": "example", "home_team": "Joshua Padley", "away_team": "Moussa Gholam",
        "commence_time": "2027-12-12T18:00:00Z",
        "bookmakers": [{"key": "book", "markets": [{"key": "h2h", "outcomes": [
            {"name": "Joshua Padley", "price": -115}, {"name": "Moussa Gholam", "price": 105},
        ]}]}],
    }]

    class Response:
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return events

    monkeypatch.setattr(ingest.requests, "get", lambda *args, **kwargs: Response())
    ingest.daily_update()
    bout = session.query(Fight).filter_by(external_id="odds_example").one()
    assert bout.fighter_a_id == canonical_id
    assert session.query(Fighter).filter_by(name="Joshua Padley").count() == 0
    assert {(s.fighter_name, s.american_odds) for s in session.query(OddsSnapshot)} == {
        ("Josh Padley", -115), ("Moussa Gholam", 105),
    }
