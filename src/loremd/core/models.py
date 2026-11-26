"""Domain models.

The frontmatter of a `.md` file is the source of truth; these models validate
it on read and on write.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MemoryType(StrEnum):
    DECISION = "decision"
    PREFERENCE = "preference"
    RULE = "rule"
    FACT = "fact"
    NOTE = "note"
    #: Where a work session stopped, for the next one to pick up.
    HANDOFF = "handoff"

    @property
    def directory(self) -> str:
        """Directory of the space where this memory type lives."""
        return _TYPE_DIRECTORIES[self]


_TYPE_DIRECTORIES: dict[MemoryType, str] = {
    MemoryType.DECISION: "decisions",
    MemoryType.PREFERENCE: "preferences",
    MemoryType.RULE: "rules",
    MemoryType.FACT: "facts",
    MemoryType.NOTE: "notes",
    MemoryType.HANDOFF: "handoffs",
}

MEMORY_DIRECTORIES = tuple(_TYPE_DIRECTORIES.values())


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    PENDING = "pending"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"
    CONFLICT = "conflict"


#: Statuses returned by search when the caller asks for nothing specific.
SEARCHABLE_STATUSES = (MemoryStatus.ACTIVE,)

#: Types returned by search when the caller asks for none: handoffs describe
#: where a session stopped, not what is true, and come back through
#: `context_resume` instead.
SEARCHABLE_TYPES = tuple(t for t in MemoryType if t is not MemoryType.HANDOFF)


class Frontmatter(BaseModel):
    """YAML header of a memory file."""

    model_config = ConfigDict(extra="allow", use_enum_values=False)

    id: str
    type: MemoryType
    title: str
    project: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: MemoryStatus = MemoryStatus.ACTIVE
    verified: bool = False
    source: str | None = None
    author: str | None = None
    created: datetime
    updated: datetime
    supersedes: str | None = None
    #: Memories a handoff relies on. Only written when set.
    sources: list[str] | None = None
    #: Other memories this one replaces too, when it merges near-duplicates:
    #: they become `superseded` along with `supersedes`. Only written when set.
    merges: list[str] | None = None
    #: Why an agent proposed this memory, shown to the reviewer. Only written
    #: when set.
    review_note: str | None = None

    @field_validator("tags", mode="before")
    @classmethod
    def _coerce_tags(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [tag.strip() for tag in value.split(",") if tag.strip()]
        return [str(tag) for tag in value]

    @field_validator("sources", "merges", mode="before")
    @classmethod
    def _coerce_id_list(cls, value: Any, info: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            value = value.split(",")
        if not isinstance(value, list | tuple):
            raise ValueError(f"{info.field_name} must be a list of memory ids")
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"{info.field_name} must be a list of memory ids")
            if item.strip() and item.strip() not in cleaned:
                cleaned.append(item.strip())
        return cleaned

    @model_validator(mode="after")
    def _sources_only_on_handoffs(self) -> Frontmatter:
        if self.sources and self.type is not MemoryType.HANDOFF:
            raise ValueError("sources are only allowed on a handoff")
        return self

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title cannot be empty")
        return value.strip()

    # Fields outside the frozen format (a human's own properties, the conflict
    # links) live in the pydantic extras and are written back as is.

    def extra(self, key: str) -> Any:
        return (self.__pydantic_extra__ or {}).get(key)

    def set_extra(self, key: str, value: Any) -> None:
        if self.__pydantic_extra__ is None:
            self.__pydantic_extra__ = {}
        self.__pydantic_extra__[key] = value

    def drop_extra(self, key: str) -> None:
        if self.__pydantic_extra__:
            self.__pydantic_extra__.pop(key, None)


class Memory(BaseModel):
    """A memory: its frontmatter, its body, and where it lives."""

    frontmatter: Frontmatter
    content: str
    space: str
    path: str

    @property
    def id(self) -> str:
        return self.frontmatter.id

    @property
    def content_hash(self) -> str:
        return content_hash(self.content)

    def embedding_text(self) -> str:
        """Text fed to the embedding model: title + project + tags + body."""
        fm = self.frontmatter
        parts = [fm.title]
        if fm.project:
            parts.append(fm.project)
        if fm.tags:
            parts.append(" ".join(fm.tags))
        parts.append(self.content)
        return "\n".join(parts)


class IndexedMemory(BaseModel):
    """A `memory_index` row, as read back by search."""

    id: str
    space_id: UUID
    space: str
    path: str
    type: MemoryType
    title: str
    project: str | None
    tags: list[str]
    status: MemoryStatus
    verified: bool
    author: str | None
    source: str | None
    content: str
    created: datetime
    updated: datetime
    supersedes: str | None = None
    sources: list[str] = Field(default_factory=list)
    merges: list[str] = Field(default_factory=list)
    review_note: str | None = None

    @property
    def replaces(self) -> list[str]:
        """Every memory this one retires once active: `supersedes`, then `merges`."""
        ids = [self.supersedes] if self.supersedes else []
        return ids + [memory_id for memory_id in self.merges if memory_id not in ids]


class SearchHit(BaseModel):
    """Search result, provenance included."""

    memory: IndexedMemory
    score: float
    rank_text: int | None = None
    rank_vector: int | None = None
    # Cosine similarity with the query, if the memory was found by vector search.
    similarity: float | None = None


class SearchResponse(BaseModel):
    matches: list[SearchHit]
    status: str = "ok"  # ok | no_match


class Space(BaseModel):
    id: UUID
    slug: str
    path: str
    description: str | None = None
    remote_url: str | None = None
    review_required: bool = False
    last_indexed_commit: str | None = None
    last_synced_at: datetime | None = None
    last_sync_error: str | None = None


def content_hash(content: str) -> str:
    """Stable hash of the body, used to skip needless reindexing."""
    return hashlib.sha256(content.strip().encode("utf-8")).hexdigest()
