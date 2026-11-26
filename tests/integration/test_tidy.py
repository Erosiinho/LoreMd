"""The monthly clean-up and the recency bonus.

Hash embeddings only tell identical texts apart, so these tests use vectors
with known cosines: a `{v:<key>}` marker in a text picks its vector.
"""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from loremd.auth.principal import Principal
from loremd.config import Settings
from loremd.core import frontmatter
from loremd.core.models import MemoryStatus, MemoryType
from loremd.core.service import Loremd
from loremd.db import Database
from loremd.embeddings.base import EmbeddingProvider
from loremd.embeddings.hash_provider import HashEmbeddingProvider
from loremd.errors import ValidationError

#: Must match TEST_DIMENSIONS in conftest.py, the schema the `settings` fixture sets.
TEST_DIMENSIONS = 64

ADMIN = Principal.admin("tidy-agent")
REVIEWER = Principal.admin("alice@acme.com", email="alice@acme.com")
MARKER = re.compile(r"\{v:([\w-]+)\}")


def _axis(*weights: tuple[int, float]) -> list[float]:
    vector = [0.0] * TEST_DIMENSIONS
    for index, weight in weights:
        vector[index] = weight
    return vector


def _at(cosine: float, base: int, other: int) -> list[float]:
    """A unit vector whose cosine with axis `base` is exactly `cosine`."""
    return _axis((base, cosine), (other, math.sqrt(1 - cosine**2)))


VECTORS = {
    "alpha": _axis((0, 1.0)),
    "alpha-near": _at(0.85, 0, 1),  # near-duplicate of alpha
    "alpha-related": _at(0.7, 0, 2),  # same subject as alpha; 0.595 with alpha-near
    "alpha-twin": _at(0.99, 0, 3),  # almost alpha, for the recency test
    "beta": _axis((4, 1.0)),
    "gamma": _axis((5, 1.0)),
}


class MarkedEmbeddings(EmbeddingProvider):
    def __init__(self) -> None:
        self.dimensions = TEST_DIMENSIONS
        self.model = "marked"
        self._fallback = HashEmbeddingProvider(TEST_DIMENSIONS)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            match = MARKER.search(text)
            if match:
                vectors.append(VECTORS[match.group(1)])
            else:
                vectors.append((await self._fallback.embed([text]))[0])
        return vectors


@pytest.fixture
async def core(settings: Settings) -> AsyncIterator[Loremd]:
    database = Database(settings.database.dsn)
    await database.connect()
    async with database.acquire() as connection:
        await connection.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await database.close()
    service = Loremd(settings, embeddings=MarkedEmbeddings())
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


async def write(core: Loremd, content: str, *, project: str | None = "shop", **kw):
    result = await core.memories.write(
        ADMIN,
        content=content,
        memory_type=kw.pop("memory_type", MemoryType.DECISION),
        space_slug=kw.pop("space", "product"),
        project=project,
        **kw,
    )
    assert result.created, "the test texts must not be caught as duplicates"
    return result.memory


async def age(core: Loremd, memory_id: str, days: int) -> None:
    """Backdates a memory in its file and in the index, as if written long ago."""
    found = await core.memories.lookup(ADMIN, memory_id)
    resolved = await core.spaces.resolve(found.space, ADMIN)
    memory = await core.memories.load_file(resolved, found)
    memory.frontmatter.updated = datetime.now(UTC) - timedelta(days=days)
    memory.frontmatter.created = memory.frontmatter.updated
    frontmatter.write_file(resolved.path / memory.path, memory)
    resolved.repo.commit([memory.path], "backdate", author_name="t", author_email="t@t")
    await core.indexer.index_memory(resolved.space, memory)


async def status(core: Loremd, memory_id: str) -> MemoryStatus:
    return (await core.memories.lookup(ADMIN, memory_id)).status


# ------------------------------------------------------------------- scan


async def test_scan_sorts_candidates_into_their_bands(core: Loremd) -> None:
    await core.spaces.create("product")
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    near = await write(core, "{v:alpha-near} Deployments use docker compose files.")
    related = await write(core, "{v:alpha-related} We deploy with Kubernetes now.")
    await write(core, "{v:beta} Invoices are in euros.")

    report = await core.tidy.scan(ADMIN, "product")

    assert [(p.first.id, p.second.id) for p in report.near_duplicates] == [
        tuple(sorted((alpha.id, near.id)))
    ]
    assert report.near_duplicates[0].similarity == pytest.approx(0.85, abs=1e-4)
    assert [{p.first.id, p.second.id} for p in report.related] == [{alpha.id, related.id}]
    assert report.stale == []
    assert not report.empty


async def test_a_pair_from_two_projects_is_not_a_contradiction(core: Loremd) -> None:
    await core.spaces.create("product")
    await write(core, "{v:alpha} We deploy with Docker Compose.", project="shop")
    await write(core, "{v:alpha-related} We deploy with Kubernetes.", project="blog")

    report = await core.tidy.scan(ADMIN, "product")

    assert report.related == []
    assert report.empty


async def test_stale_memories_are_reported_oldest_first(core: Loremd) -> None:
    await core.spaces.create("product")
    old = await write(core, "{v:beta} Invoices are in euros.")
    older = await write(core, "{v:gamma} The office is in Lyon.")
    await write(core, "{v:alpha} We deploy with Docker Compose.")
    await age(core, old.id, 200)
    await age(core, older.id, 400)

    report = await core.tidy.scan(ADMIN, "product")

    assert [memory.id for memory in report.stale] == [older.id, old.id]


async def test_handoffs_and_superseded_memories_are_left_alone(core: Loremd) -> None:
    await core.spaces.create("product")
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    await core.memories.supersede(
        ADMIN, alpha.id, "{v:gamma} We deploy with Nomad.", "moved", title="Nomad"
    )
    await write(core, "{v:alpha-near} Deployments use docker compose files.")

    report = await core.tidy.scan(ADMIN, "product")

    assert report.near_duplicates == []


# --------------------------------------------------------------- proposals


async def test_a_proposed_merge_waits_for_review_and_deletes_nothing(core: Loremd) -> None:
    await core.spaces.create("product")  # no review on this space
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    near = await write(core, "{v:alpha-near} Deployments use docker compose files.")

    result = await core.memories.supersede(
        ADMIN,
        near.id,
        "{v:gamma} We deploy with Docker Compose files, one per service.",
        "merge two near-duplicates",
        merges=[alpha.id],
        propose=True,
    )

    assert result.pending
    proposal = result.memory
    assert proposal.frontmatter.status is MemoryStatus.PENDING
    assert proposal.frontmatter.supersedes == near.id
    assert proposal.frontmatter.merges == [alpha.id]
    assert proposal.frontmatter.review_note == "merge two near-duplicates"
    # Until a human decides, both originals stay active and searchable.
    assert await status(core, alpha.id) is MemoryStatus.ACTIVE
    assert await status(core, near.id) is MemoryStatus.ACTIVE
    # The next scan leaves them out instead of proposing the same thing again.
    report = await core.tidy.scan(ADMIN, "product")
    assert report.near_duplicates == []
    assert report.skipped == 2

    indexed = (await core.review.queue(REVIEWER))[0]
    assert [m.id for m in await core.review.replaced(REVIEWER, indexed)] == [near.id, alpha.id]
    await core.review.approve(REVIEWER, proposal.id)

    assert await status(core, proposal.id) is MemoryStatus.ACTIVE
    assert await status(core, alpha.id) is MemoryStatus.SUPERSEDED
    assert await status(core, near.id) is MemoryStatus.SUPERSEDED
    for memory in (alpha, near):
        found = await core.memories.lookup(ADMIN, memory.id)
        resolved = await core.spaces.resolve(found.space, ADMIN)
        assert (resolved.path / found.path).exists(), "a merge never deletes a file"


async def test_a_rejected_proposal_holds_until_the_memory_changes(core: Loremd) -> None:
    await core.spaces.create("product")
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    near = await write(core, "{v:alpha-near} Deployments use docker compose files.")
    result = await core.memories.supersede(
        ADMIN, near.id, "{v:gamma} Merged.", "merge", merges=[alpha.id], propose=True
    )
    await core.review.reject(REVIEWER, result.memory.id, "they say different things")

    assert (await core.tidy.scan(ADMIN, "product")).near_duplicates == []
    assert await status(core, alpha.id) is MemoryStatus.ACTIVE

    await core.memories.update(
        ADMIN, alpha.id, "{v:alpha} We deploy with Docker Compose v2.", "precision"
    )
    assert len((await core.tidy.scan(ADMIN, "product")).near_duplicates) == 1


async def test_a_direct_supersede_retires_the_merged_memories_too(core: Loremd) -> None:
    await core.spaces.create("product")
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    near = await write(core, "{v:alpha-near} Deployments use docker compose files.")

    result = await core.memories.supersede(
        ADMIN, near.id, "{v:gamma} Merged.", "merge", merges=[alpha.id]
    )

    assert not result.pending
    assert await status(core, near.id) is MemoryStatus.SUPERSEDED
    assert await status(core, alpha.id) is MemoryStatus.SUPERSEDED


async def test_a_merge_stays_within_one_space_and_active_memories(core: Loremd) -> None:
    await core.spaces.create("product")
    await core.spaces.create("other")
    alpha = await write(core, "{v:alpha} We deploy with Docker Compose.")
    elsewhere = await write(core, "{v:beta} Invoices are in euros.", space="other")
    retired = await write(core, "{v:gamma} The office is in Lyon.")
    await core.memories.supersede(
        ADMIN, retired.id, "{v:alpha-twin} Office moved.", "moved", title="Office"
    )

    with pytest.raises(ValidationError, match="one space"):
        await core.memories.supersede(
            ADMIN, alpha.id, "x", "merge", merges=[elsewhere.id], propose=True
        )
    with pytest.raises(ValidationError, match="superseded"):
        await core.memories.supersede(
            ADMIN, alpha.id, "x", "merge", merges=[retired.id], propose=True
        )
    assert await status(core, alpha.id) is MemoryStatus.ACTIVE


# ----------------------------------------------------------------- recency


@pytest.mark.parametrize(("boost", "first"), [(0.0, "old"), (0.05, "new")])
async def test_recency_breaks_near_ties(
    core: Loremd, settings: Settings, boost: float, first: str
) -> None:
    await core.spaces.create("product")
    old = await write(core, "{v:alpha} Release train every two weeks.")
    new = await write(core, "{v:alpha-twin} Release train every fortnight.", dedup=False)
    await age(core, old.id, 400)
    settings.search.recency_boost = boost

    # The query matches no keyword: only the vectors rank, old at 1.0, new at 0.99.
    found = await core.search.search(ADMIN, query="{v:alpha} zzz")

    ids = [hit.memory.id for hit in found.matches]
    assert ids[0] == (old.id if first == "old" else new.id)


async def test_recency_never_beats_a_clearly_better_match(core: Loremd, settings: Settings) -> None:
    await core.spaces.create("product")
    old = await write(core, "{v:alpha} Release train every two weeks.")
    await write(core, "{v:alpha-near} Release cadence.")
    await age(core, old.id, 400)
    settings.search.recency_boost = 0.05

    # The old memory matches the keyword and the vector, the new one only the vector.
    found = await core.search.search(ADMIN, query="{v:alpha} two weeks")

    assert found.matches[0].memory.id == old.id
