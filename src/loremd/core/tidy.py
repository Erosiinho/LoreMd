"""Periodic clean-up of a space: near-duplicates, possible contradictions, stale entries.

The scan is read-only and deterministic: it reports candidates, nothing more.
Judging them takes a reader — an agent run on a schedule, or a human with
`loremd tidy` — who proposes replacements with `memory_supersede(propose=True)`.
Those land in the review queue as pending memories; the memories they would
replace stay active until a human approves. Nothing is ever deleted.

Memories a proposal already deals with are left out: a pending one waits for
a human, and a rejected one is a human's answer until the memory changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ..auth.principal import Principal, Scope
from ..config import Settings
from ..db import Database
from ..db.repositories import MemoryIndexRepository
from .audit import AuditService
from .models import SEARCHABLE_TYPES, IndexedMemory
from .spaces import SpaceService


@dataclass
class SimilarPair:
    """Two active memories close enough to be looked at together."""

    first: IndexedMemory
    second: IndexedMemory
    similarity: float

    @property
    def older(self) -> IndexedMemory:
        return min(self.first, self.second, key=lambda memory: memory.updated)

    @property
    def newer(self) -> IndexedMemory:
        return self.second if self.older is self.first else self.first


@dataclass
class TidyReport:
    space: str
    project: str | None
    #: Similarity in [tidy.near_duplicate_min, write.dedup_threshold).
    near_duplicates: list[SimilarPair] = field(default_factory=list)
    #: Same project, similarity in [tidy.related_min, tidy.near_duplicate_min).
    related: list[SimilarPair] = field(default_factory=list)
    #: Not updated for tidy.stale_days, oldest first.
    stale: list[IndexedMemory] = field(default_factory=list)
    #: Memories left out because a pending or rejected proposal deals with them.
    skipped: int = 0
    thresholds: dict[str, float] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not (self.near_duplicates or self.related or self.stale)


class TidyService:
    def __init__(
        self,
        database: Database,
        spaces: SpaceService,
        audit: AuditService,
        settings: Settings,
    ) -> None:
        self._db = database
        self._spaces = spaces
        self._audit = audit
        self._settings = settings

    async def scan(
        self,
        principal: Principal,
        space_slug: str,
        *,
        project: str | None = None,
        now: datetime | None = None,
    ) -> TidyReport:
        """Lists what deserves a second look in a space. Changes nothing."""
        principal.require_scope(Scope.READ)
        resolved = await self._spaces.resolve(space_slug, principal)
        config = self._settings.tidy
        upper = min(self._settings.write.dedup_threshold, 1.0 + 1e-9)
        near_min = config.near_duplicate_min
        related_min = min(config.related_min, near_min)
        types = [t.value for t in SEARCHABLE_TYPES]
        moment = now or datetime.now(UTC)

        report = TidyReport(
            space=resolved.slug,
            project=project,
            thresholds={
                "near_duplicate_min": near_min,
                "near_duplicate_max": self._settings.write.dedup_threshold,
                "related_min": related_min,
                "stale_days": float(config.stale_days),
            },
        )

        async with self._db.acquire() as connection:
            repository = MemoryIndexRepository(connection)
            handled = sorted(await repository.proposal_targets(resolved.space.id))
            near = await repository.similar_pairs(
                resolved.space.id,
                min_similarity=near_min,
                max_similarity=upper,
                memory_types=types,
                project=project,
                exclude_ids=handled,
                limit=config.max_items,
            )
            related = (
                await repository.similar_pairs(
                    resolved.space.id,
                    min_similarity=related_min,
                    max_similarity=near_min,
                    memory_types=types,
                    project=project,
                    same_project=True,
                    exclude_ids=handled,
                    limit=config.max_items,
                )
                if related_min < near_min
                else []
            )
            stale = (
                await repository.stale(
                    resolved.space.id,
                    updated_before=moment - timedelta(days=config.stale_days),
                    memory_types=types,
                    project=project,
                    exclude_ids=handled,
                    limit=config.max_items,
                )
                if config.stale_days > 0
                else []
            )
            ids = {memory_id for a, b, _ in near + related for memory_id in (a, b)}
            memories = {
                memory.id: memory
                for memory in await repository.get_many(sorted(ids), [resolved.space.id])
            }
            report.skipped = len(handled)

        report.near_duplicates = _pairs(near, memories)
        report.related = _pairs(related, memories)
        report.stale = stale

        await self._audit.record(
            principal,
            "memory_tidy_scan",
            target=resolved.slug,
            space_id=resolved.space.id,
            meta={
                "project": project,
                "near_duplicates": len(report.near_duplicates),
                "related": len(report.related),
                "stale": len(report.stale),
                "skipped": report.skipped,
            },
        )
        return report


def _pairs(
    rows: list[tuple[str, str, float]], memories: dict[str, IndexedMemory]
) -> list[SimilarPair]:
    return [
        SimilarPair(first=memories[a], second=memories[b], similarity=similarity)
        for a, b, similarity in rows
        if a in memories and b in memories
    ]
