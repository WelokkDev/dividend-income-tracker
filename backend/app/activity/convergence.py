"""Whether a row a source reports is an activity already recorded."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.activity.writer import FX_FACTS, Detail, Scope, agree, in_scope
from app.models import Activity, SourceRow
from app.models.activity import Lifecycle, Source
from app.models.imports import Hold


@dataclass(frozen=True)
class Candidate:
    scope: Scope
    detail: Detail
    facts: Mapping[str, object]
    stable: bool
    """Whether its source's own id identifies it for good."""
    run_id: int


@dataclass
class _Recorded:
    activity: Activity
    facts: Mapping[str, object]
    sources: set[str] = field(default_factory=set)
    """The sources with a row that is this activity."""
    stable_sources: set[str] = field(default_factory=set)
    runs: set[int] = field(default_factory=set)
    """The runs that brought those rows."""

    def same(self, candidate: Candidate) -> bool:
        if self.activity.source == Source.MANUAL:
            return agree(candidate.detail, self.facts, candidate.facts)
        names = [name for name in candidate.facts if name not in FX_FACTS]
        return all(self.facts[name] == candidate.facts[name] for name in names)


def converge(
    session: Session, source: str, candidates: Sequence[Candidate]
) -> list[int | Hold | None]:
    """What becomes of each of `source`'s new rows: the id of the active activity it already
    is, a reason to hold it, or `None` for a new activity. The caller holds the account.

    A row is compared with the active activities of its account, instrument, type, and date as
    they stood before this batch. It is one it equals, the FX rate aside, that `source` has no
    row for yet; identical rows pair with identical activities one for one, in order, and
    unequal counts hold them all. With nothing recorded there it is new, and so is a row with a
    stable id where every activity there has one from `source` too, this batch's included.
    Otherwise it is held. An activity another row of the same run is counts as nothing there: a
    run lists each of its rows once, however late one is settled.
    """
    found: dict[Scope, list[_Recorded]] = {}
    groups: dict[tuple[object, ...], list[int]] = defaultdict(list)
    for index, candidate in enumerate(candidates):
        if candidate.scope not in found:
            found[candidate.scope] = _recorded(session, candidate.scope, candidate.detail)
        compared = tuple(v for name, v in candidate.facts.items() if name not in FX_FACTS)
        groups[candidate.scope, *compared].append(index)

    decided: list[int | Hold | None] = [None] * len(candidates)
    unmatched: list[list[int]] = []
    for indexes in groups.values():
        group = [candidates[index] for index in indexes]
        outcomes = _match(source, group, found[group[0].scope])
        if outcomes is None:
            unmatched.append(indexes)
            continue
        for index, outcome in zip(indexes, outcomes, strict=True):
            decided[index] = outcome
    for indexes in unmatched:
        group = [candidates[index] for index in indexes]
        outcome = _unmatched(source, group, found[group[0].scope])
        for index in indexes:
            decided[index] = outcome
    return decided


def _match(
    source: str, group: Sequence[Candidate], recorded: Sequence[_Recorded]
) -> Sequence[int | Hold] | None:
    """The activities a group of identical rows is, which no other group of `source` can then
    be, or `None` when it equals none that is free."""
    free = [item for item in recorded if item.same(group[0]) and source not in item.sources]
    if not free:
        return None
    paired = len(free) == len(group)
    for item in free:
        item.sources.add(source)
        if paired and _stable(group):
            item.stable_sources.add(source)
    return [item.activity.id for item in free] if paired else [Hold.MULTIPLICITY] * len(group)


def _unmatched(
    source: str, group: Sequence[Candidate], recorded: Sequence[_Recorded]
) -> Hold | None:
    """What becomes of a group of identical rows that equals no free activity."""
    recorded = [item for item in recorded if group[0].run_id not in item.runs]
    reported = all(source in item.stable_sources for item in recorded)
    if not recorded or (_stable(group) and reported):
        return None
    if any(item.same(group[0]) for item in recorded):
        return Hold.MULTIPLICITY
    if any(item.activity.source == Source.MANUAL or item.sources - {source} for item in recorded):
        return Hold.CONFLICT
    return Hold.CORRECTION


def _stable(group: Sequence[Candidate]) -> bool:
    return all(candidate.stable for candidate in group)


def _recorded(session: Session, scope: Scope, detail: Detail) -> list[_Recorded]:
    rows = session.execute(
        select(Activity, detail)
        .join(detail, detail.activity_id == Activity.id)
        .where(
            *in_scope(scope),
            Activity.event_type == scope.event_type,
            Activity.lifecycle_status == Lifecycle.ACTIVE,
        )
        .order_by(Activity.same_day_order, Activity.id)
    ).all()
    recorded = {
        activity.id: _Recorded(
            activity, {column.name: getattr(facts, column.name) for column in detail.__table__.c}
        )
        for activity, facts in rows
    }
    for activity_id, source, stable, run_id in session.execute(
        select(Activity.id, SourceRow.source, SourceRow.stable, SourceRow.run_id)
        .join(SourceRow, SourceRow.activity_id == Activity.id)
        .where(Activity.id.in_(recorded))
    ):
        recorded[activity_id].sources.add(source)
        recorded[activity_id].runs.add(run_id)
        if stable:
            recorded[activity_id].stable_sources.add(source)
    return list(recorded.values())
