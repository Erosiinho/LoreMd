"""Obsidian wikilinks next to the IDs that point to other memories.

Relations between memories are stored as ULIDs (`supersedes`, `merges`, `sources`,
the conflict links), which Obsidian cannot follow. Each of them gets a companion
property holding `[[path/without-extension]]` links: Obsidian reads links in
properties, so they show up in the graph view and the backlinks.

The IDs stay the source of truth; the links are derived from them and rewritten
on every write. An ID whose file cannot be found gets no link.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .models import MEMORY_DIRECTORIES, Memory

#: ID field → property holding its wikilink(s).
LINK_FIELDS = {
    "supersedes": "supersedes_link",
    "merges": "merge_links",
    "sources": "source_links",
    "conflict_of": "conflict_of_link",
    "conflict_copy": "conflict_copy_link",
}

#: Finds the relative path (`decisions/foo-abcdef.md`) of a memory ID, or None.
Resolver = Callable[[str], str | None]

_ID_LINE = re.compile(r"^id:\s*['\"]?([0-9A-Za-z]+)['\"]?\s*$", re.MULTILINE)
_HEADER_BYTES = 4096


def wikilink(relative_path: str) -> str:
    """`decisions/foo-abcdef.md` → `[[decisions/foo-abcdef]]`."""
    return f"[[{PurePosixPath(relative_path).with_suffix('').as_posix()}]]"


def _file_id(file_path: Path) -> str | None:
    try:
        with file_path.open(encoding="utf-8") as handle:
            head = handle.read(_HEADER_BYTES)
    except (OSError, UnicodeDecodeError):
        return None
    match = _ID_LINE.search(head)
    return match.group(1) if match else None


def space_resolver(root: Path) -> Resolver:
    """Resolves IDs from the files of a space.

    File names end with the last six characters of the ID (memory or conflict
    copy alike), so a glob narrows the search and the `id` line settles it.
    """
    cache: dict[str, str | None] = {}

    def resolve(memory_id: str) -> str | None:
        if memory_id not in cache:
            cache[memory_id] = None
            suffix = memory_id[-6:].lower()
            for directory in MEMORY_DIRECTORIES:
                base = root / directory
                if not base.is_dir():
                    continue
                for candidate in sorted(base.rglob(f"*-{suffix}.md")):
                    if _file_id(candidate) == memory_id:
                        cache[memory_id] = candidate.relative_to(root).as_posix()
                        break
                if cache[memory_id] is not None:
                    break
        return cache[memory_id]

    return resolve


def refresh_links(memory: Memory, resolve: Resolver) -> None:
    """Sets the link properties from the ID fields; drops those with nothing to point to."""
    fm = memory.frontmatter
    for field, link_key in LINK_FIELDS.items():
        value = getattr(fm, field, None) if field in type(fm).model_fields else fm.extra(field)
        ids = [value] if isinstance(value, str) else list(value or [])
        paths = [path for path in (resolve(i) for i in ids if i) if path]
        if not paths:
            fm.drop_extra(link_key)
        elif isinstance(value, str):
            fm.set_extra(link_key, wikilink(paths[0]))
        else:
            fm.set_extra(link_key, [wikilink(path) for path in paths])
