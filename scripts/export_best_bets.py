"""
Export daily best bets for the Sports Picks Grid aggregator.

Publishes only explicitly validated model signals. Raw odds stay in SQLite
and on the odds board, including bouts withheld from the picks feed.
"""
from __future__ import annotations

import json
import math
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Allow imports from repo root
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import desc
from sqlalchemy.orm import Session

try:
    from data.db import Fight, Fighter, OddsSnapshot, ModelPrediction
    from config import DB_URL
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(DB_URL, connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    DB_AVAILABLE = True
except Exception as e:
    print(f"[boxing export] DB import error: {e}")
    DB_AVAILABLE = False

OUT_PATH = ROOT / "data_files" / "best_bets_today.json"
LOOKAHEAD_DAYS = 14   # fights can be announced further ahead
MIN_EDGE = 0.03       # 3% minimum edge
# Neither v1 model qualifies: historical features include present-day Fighter
# stats/Elo and the previous evaluation does not establish point-in-time validity.
# Only set this to a new version after time-ordered, bout-level evaluation.
APPROVED_MODEL_VERSION: str | None = None


def _american_to_prob(odds: int) -> float:
    """Convert American moneyline to implied probability (without vig)."""
    if odds is None:
        return 0.5
    if odds > 0:
        return 100.0 / (odds + 100.0)
    else:
        return abs(odds) / (abs(odds) + 100.0)


def _tier(edge: float) -> str:
    if edge >= 0.06:
        return "Elite"
    elif edge >= 0.03:
        return "Strong"
    elif edge >= 0.01:
        return "Good"
    return "Standard"


def fighter_coverage(session: Session, fighter, before: date) -> dict:
    """Count only known results from before the bout, not career totals."""
    prior = session.query(Fight).filter(
        (Fight.fighter_a_id == fighter.id) | (Fight.fighter_b_id == fighter.id),
        Fight.is_upcoming.is_(False),
        Fight.fight_date < before,
        Fight.result.in_(("A", "B")),
    ).count()
    return {
        "prior_results": prior,
        "missing": [field for field in ("birth_date", "height_cm", "reach_cm", "stance")
                    if not getattr(fighter, field, None)],
    }


def get_bets(
    session: Session, *, today: date | None = None,
    approved_model: str | None = APPROVED_MODEL_VERSION,
    audit: list[dict] | None = None,
) -> list[dict]:
    today = today or datetime.now(timezone.utc).date()
    cutoff = today + timedelta(days=LOOKAHEAD_DAYS)
    bets: list[dict] = []
    audit = audit if audit is not None else []

    fights = (
        session.query(Fight)
        .filter(Fight.is_upcoming == True)
        .filter(Fight.fight_date >= today)
        .filter(Fight.fight_date <= cutoff)
        .order_by(Fight.fight_date, Fight.id)
        .all()
    )

    for fight in fights:
        fa: Fighter | None = session.get(Fighter, fight.fighter_a_id)
        fb: Fighter | None = session.get(Fighter, fight.fighter_b_id)
        entry = {"fight_id": fight.id, "date": fight.fight_date.isoformat()}
        audit.append(entry)
        if not fa or not fb:
            entry["status"] = "missing_fighter"
            continue

        entry["fighters"] = [fa.name, fb.name]
        entry["coverage"] = [fighter_coverage(session, f, fight.fight_date) for f in (fa, fb)]
        predictions = (
            session.query(ModelPrediction)
            .filter(ModelPrediction.fight_id == fight.id)
            .order_by(desc(ModelPrediction.predicted_at), desc(ModelPrediction.id))
            .all()
        )
        by_model = {}
        for prediction in predictions:
            by_model.setdefault(prediction.model_version, prediction)
        entry["models"] = {
            name: row.fighter_a_win_prob for name, row in by_model.items()
            if row.fighter_a_win_prob is not None and math.isfinite(row.fighter_a_win_prob)
        }

        if any(item["prior_results"] == 0 for item in entry["coverage"]):
            entry["status"] = "missing_prior_results"
            continue
        if not approved_model:
            entry["status"] = "no_validated_model"
            continue
        pred = by_model.get(approved_model)
        if (pred is None or pred.fighter_a_name != fa.name or pred.fighter_b_name != fb.name):
            entry["status"] = "missing_approved_prediction"
            continue
        probability = pred.fighter_a_win_prob
        if probability is None or not math.isfinite(probability) or not 0 < probability < 1:
            entry["status"] = "invalid_probability"
            continue
        if round(probability, 4) == 0.5:
            entry["status"] = "neutral_prediction"
            continue
        model_prob_a = float(probability)

        # Latest odds snapshot for fighter A
        snap_a = (
            session.query(OddsSnapshot)
            .filter(OddsSnapshot.fight_id == fight.id)
            .filter(OddsSnapshot.fighter_name == fa.name)
            .order_by(desc(OddsSnapshot.snapshot_time))
            .first()
        )
        snap_b = (
            session.query(OddsSnapshot)
            .filter(OddsSnapshot.fight_id == fight.id)
            .filter(OddsSnapshot.fighter_name == fb.name)
            .order_by(desc(OddsSnapshot.snapshot_time))
            .first()
        )

        # Determine the better side to bet
        if snap_a and snap_a.american_odds is not None:
            implied_a = _american_to_prob(snap_a.american_odds)
            edge_a = model_prob_a - implied_a
        else:
            implied_a = None
            edge_a = 0.0

        model_prob_b = 1.0 - model_prob_a
        if snap_b and snap_b.american_odds is not None:
            implied_b = _american_to_prob(snap_b.american_odds)
            edge_b = model_prob_b - implied_b
        else:
            implied_b = None
            edge_b = 0.0

        # Pick the side with the better edge
        if edge_a >= edge_b and edge_a >= MIN_EDGE:
            pick_name = fa.name
            confidence = round(model_prob_a, 4)
            edge = round(edge_a, 4)
            odds = snap_a.american_odds if snap_a else None
        elif edge_b >= MIN_EDGE:
            pick_name = fb.name
            confidence = round(model_prob_b, 4)
            edge = round(edge_b, 4)
            odds = snap_b.american_odds if snap_b else None
        else:
            entry["status"] = "no_qualifying_edge"
            continue

        game_date = fight.fight_date.isoformat() if fight.fight_date else date.today().isoformat()
        game_str = f"{fa.name} vs {fb.name}"
        event_name = fight.event_name or ""
        weight_class = fight.weight_class or ""
        notes_parts = [p for p in [event_name, weight_class] if p]

        entry["status"] = "exported"
        bets.append({
            "game_date":  game_date,
            "game":       game_str,
            "game_time":  "",
            "bet_type":   "moneyline",
            "pick":       pick_name,
            "confidence": confidence,
            "edge":       edge,
            "odds":       odds,
            "tier":       _tier(edge),
            "notes":      " | ".join(notes_parts),
            "model_version": pred.model_version,
        })

    return bets


def main() -> None:
    audit: list[dict] = []
    bets: list[dict] = []
    if DB_AVAILABLE:
        with SessionLocal() as session:
            bets = get_bets(session, audit=audit)
    counts = Counter(row["status"] for row in audit)
    for row in audit:
        print("[boxing audit]", json.dumps(row, ensure_ascii=True, sort_keys=True))
    now = datetime.now(timezone.utc)
    status = "ok" if bets else "no_picks"
    if not APPROVED_MODEL_VERSION:
        status = "release_hold"
    if not DB_AVAILABLE:
        status = "pipeline_failed"
    payload = {
        "meta": {
            "sport": "Boxing",
            "generated_at": now.isoformat(),
            "model_version": APPROVED_MODEL_VERSION,
            "season": str(now.year),
            "status": status,
            "lookahead_days": LOOKAHEAD_DAYS,
            "notes": ("Public picks are paused until a model passes point-in-time validation."
                      if status == "release_hold" else ""),
            # Global release blockers are independent of the per-fight audit.
            # A bout missing history does not imply that a model was approved.
            "release_blockers": [] if APPROVED_MODEL_VERSION else ["no_validated_model"],
            "audit": dict(counts),
        },
        "bets": bets,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=OUT_PATH.parent, delete=False
    ) as f:
        temporary = Path(f.name)
        try:
            json.dump(payload, f, indent=2, allow_nan=False)
        except Exception:
            f.close()
            temporary.unlink()
            raise
    try:
        temporary.replace(OUT_PATH)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"[boxing export] Wrote {len(bets)} bets -> {OUT_PATH} ({dict(counts)})")


if __name__ == "__main__":
    main()
