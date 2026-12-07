"""Reviewed identities and bout results. No similarity-based identity matching."""

from dataclasses import dataclass
from datetime import date
import unicodedata

from sqlalchemy import and_, func, null, or_
from sqlalchemy.orm import Session

from data.db import EloHistory, Fight, Fighter, FightStats, ModelPrediction, OddsSnapshot


def name_key(name: str) -> str:
    # Preserve punctuation, accents and token order unless an alias is reviewed.
    return " ".join(unicodedata.normalize("NFC", name).split()).casefold()


@dataclass(frozen=True)
class Identity:
    name: str
    external_id: str
    alias: str
    placeholder_id: str
    source: str


IDENTITIES = (
    Identity("Josh Padley", "scraped_josh_padley", "Joshua Padley",
             "seed_joshua_padley",
             "https://wbcboxing.com/en/shakur-stevenson-stops-brave-joshua-padley-nine/"),
    Identity("Can Xu", "seed_can_xu", "Xu Can", "seed_xu_can",
             "https://www.wbaboxing.com/boxing-news/can-xu-is-ready-for-his-wba-title-defense-against-wood"),
)
_BY_NAME = {
    name_key(name): identity
    for identity in IDENTITIES
    for name in (identity.name, identity.alias)
}


def verified_fighter(session: Session, name: str) -> Fighter | None:
    identity = _BY_NAME.get(name_key(name))
    if identity is None:
        return None
    fighter = session.query(Fighter).filter_by(external_id=identity.external_id).one_or_none()
    if fighter is None:
        # Do not silently introduce a second canonical row on a changed database.
        same_name = session.query(Fighter).filter(
            func.lower(Fighter.name) == identity.name.lower()
        ).first()
        if same_name is not None:
            raise ValueError(f"Review identity for {identity.name}: unexpected stable ID")
        fighter = Fighter(name=identity.name, external_id=identity.external_id)
        session.add(fighter)
        session.flush()
    elif name_key(fighter.name) != name_key(identity.name):
        raise ValueError(f"Review identity for {identity.name}: stable ID has a different name")
    return fighter


def canonical_outcome(name: str | None, fighters: tuple[Fighter, Fighter]) -> str | None:
    """Normalize a bookmaker label only against the two known event participants."""
    if not name:
        return None
    key = name_key(name)
    identity = _BY_NAME.get(key)
    for fighter in fighters:
        if key == name_key(fighter.name) or (
            identity is not None and identity.external_id == fighter.external_id
        ):
            return fighter.name
    return None


def reconcile_aliases(session: Session) -> int:
    """Move only odds-only, un-enriched placeholders; keep fight IDs and prices."""
    repaired = 0
    for identity in IDENTITIES:
        duplicate = session.query(Fighter).filter_by(external_id=identity.placeholder_id).one_or_none()
        if duplicate is None:
            continue
        if name_key(duplicate.name) != name_key(identity.alias) or any(
            getattr(duplicate, field) for field in (
                "boxrec_id", "wins", "losses", "draws", "no_contests", "ko_wins",
                "tko_wins", "height_cm", "reach_cm", "stance", "birth_date", "nationality",
                "weight_class", "style_tag", "image_url",
            )
        ) or duplicate.elo_rating not in (None, 1500.0):
            raise ValueError(f"Refusing to merge enriched or unexpected record: {identity.placeholder_id}")

        bouts = session.query(Fight).filter(
            or_(Fight.fighter_a_id == duplicate.id, Fight.fighter_b_id == duplicate.id)
        ).all()
        if any(not (bout.external_id or "").startswith("odds_") or bout.result is not None
               for bout in bouts) or any(
            session.query(model.id).filter_by(fighter_id=duplicate.id).first()
            for model in (FightStats, EloHistory)
        ):
            raise ValueError(f"Refusing to merge a record with historical results or stats: {duplicate.name}")

        canonical = verified_fighter(session, identity.name)
        for bout in bouts:
            if canonical.id in (bout.fighter_a_id, bout.fighter_b_id):
                raise ValueError(f"Alias would create a self-match in {bout.external_id}")
            other_id = bout.fighter_b_id if bout.fighter_a_id == duplicate.id else bout.fighter_a_id
            peers = session.query(Fight).filter(
                Fight.id != bout.id, Fight.fight_date == bout.fight_date,
                or_(and_(Fight.fighter_a_id == canonical.id, Fight.fighter_b_id == other_id),
                    and_(Fight.fighter_a_id == other_id, Fight.fighter_b_id == canonical.id)),
            )
            if peers.first() is not None:
                raise ValueError(f"Alias would create a duplicate bout: {bout.external_id}")
            if bout.fighter_a_id == duplicate.id:
                bout.fighter_a_id = canonical.id
            else:
                bout.fighter_b_id = canonical.id
            for snapshot in session.query(OddsSnapshot).filter_by(fight_id=bout.id):
                if snapshot.fighter_name and name_key(snapshot.fighter_name) == name_key(identity.alias):
                    snapshot.fighter_name = canonical.name
            # The old cached probability was computed with the wrong fighter row.
            session.query(ModelPrediction).filter_by(fight_id=bout.id).delete()
        session.flush()
        session.delete(duplicate)
        repaired += 1
    session.flush()
    return repaired


@dataclass(frozen=True)
class VerifiedBout:
    key: str
    day: str
    winner: str
    loser: str
    weight: str
    method: str
    last_round: int
    rounds: int | None
    belt: str | None
    source: str


# Source-backed finished bouts only. These are partial histories, not career totals.
BOUTS = (
    VerifiedBout("can-xu-rojas", "2019-01-26", "Can Xu", "Jesus Rojas", "Featherweight",
                 "UD", 12, 12, "WBA", "https://www.wbaboxing.com/wba-boxer-profile?id=3873"),
    VerifiedBout("can-xu-kubo", "2019-05-26", "Can Xu", "Shun Kubo", "Featherweight",
                 "TKO", 6, 12, "WBA",
                 "https://www.wbaboxing.com/wp-content/uploads/championships-reports/2019/WBA-Championships-Report-August-2019.pdf#page=29"),
    VerifiedBout("can-xu-robles", "2019-11-23", "Can Xu", "Manny Robles III", "Featherweight",
                 "UD", 12, 12, "WBA",
                 "https://www.wbaboxing.com/wp-content/uploads/championships-reports/2020/WBA-CHAMPIONSHIPS-REPORT-JUNE-2020.pdf#page=37"),
    VerifiedBout("wood-can-xu", "2021-07-31", "Leigh Wood", "Can Xu", "Featherweight",
                 "TKO", 12, 12, "WBA",
                 "https://www.matchroomboxing.com/news/wood-rips-wba-featherweight-world-title-from-xu-can/"),
    VerifiedBout("leo-lopez", "2024-08-10", "Angelo Leo", "Luis Alberto Lopez", "Featherweight",
                 "KO", 10, 12, "IBF", "https://toprank.com/events/lopez-vs-leo"),
    VerifiedBout("padley-chamberlain", "2024-09-21", "Josh Padley", "Mark Chamberlain", "Super Lightweight",
                 "UD", 10, 10, None, "https://queensberry.co.uk/pages/mark-chamberlain"),
    VerifiedBout("padley-bellotti", "2025-10-11", "Josh Padley", "Reece Bellotti", "Super Featherweight",
                 "UD", 10, 10, "WBA International",
                 "https://www.wbaboxing.com/boxing-news/makhmudov-and-padley-dominate-to-capture-wba-titles"),
    VerifiedBout("gholam-perouene", "2021-09-11", "Moussa Gholam", "Mauro Alex Perouene", "Super Featherweight",
                 "TKO", 9, None, None, "https://www.matchroomboxing.com/events/lejarraga-vs-charrat/"),
    VerifiedBout("soro-prestot", "2019-07-20", "Michel Soro", "Anderson Prestot", "Super Welterweight",
                 "TKO", 5, 12, "WBA Gold",
                 "https://www.wbaboxing.com/wp-content/uploads/championships-reports/2019/WBA-Championships-Report-August-2019.pdf#page=19"),
    VerifiedBout("soro-vitu", "2019-11-15", "Michel Soro", "Cedric Vitu", "Super Welterweight",
                 "TKO", 5, 12, "WBA Gold",
                 "https://www.wbaboxing.com/boxing-news/soro-continues-as-gold-champion-with-victory-over-vitu"),
    VerifiedBout("liddard-conway", "2025-10-17", "George Liddard", "Kieron Conway", "Middleweight",
                 "TKO", 10, 12, None, "https://www.youtube.com/watch?v=WIF6gxOtlwk"),
)


def import_results(session: Session, resolve_fighter) -> int:
    """Deduplicate by source ID or exact date and fighter IDs, even if sides differ."""
    added = 0
    for bout in BOUTS:
        day = date.fromisoformat(bout.day)
        if day >= date.today():
            raise ValueError(f"Not a historical result: {bout.key}")
        winner = resolve_fighter(session, bout.winner)
        loser = resolve_fighter(session, bout.loser)
        if winner.id == loser.id:
            raise ValueError(f"Invalid result with same fighter twice: {bout.key}")
        ext_id = f"verified_{bout.key}"
        match = session.query(Fight).filter(
            or_(Fight.external_id == ext_id,
                and_(Fight.fight_date == day,
                     or_(and_(Fight.fighter_a_id == winner.id, Fight.fighter_b_id == loser.id),
                         and_(Fight.fighter_a_id == loser.id, Fight.fighter_b_id == winner.id))))
        ).one_or_none()
        if match is not None:
            if (
                match.fight_date != day
                or {match.fighter_a_id, match.fighter_b_id} != {winner.id, loser.id}
            ):
                raise ValueError(f"Conflicting source ID for {bout.key} ({bout.source})")
            result = "A" if match.fighter_a_id == winner.id else "B"
            if match.result is not None:
                if match.result != result:
                    raise ValueError(f"Conflicting result for {bout.key} ({bout.source})")
                continue
            match.result = result
            match.method = bout.method
            match.round_ended = bout.last_round
            if bout.rounds is not None:
                match.total_rounds = bout.rounds
            match.is_upcoming = False
            match.weight_class = match.weight_class or bout.weight
            if bout.belt:
                match.title_fight = True
                match.sanctioning_body = match.sanctioning_body or bout.belt
        else:
            session.add(Fight(
                external_id=ext_id, fighter_a_id=winner.id, fighter_b_id=loser.id,
                fight_date=day, weight_class=bout.weight, result="A", method=bout.method,
                round_ended=bout.last_round, total_rounds=bout.rounds if bout.rounds is not None else null(),
                is_upcoming=False,
                title_fight=bool(bout.belt), sanctioning_body=bout.belt,
            ))
        added += 1
    session.flush()
    return added
