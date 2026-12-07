from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from loremd.core import frontmatter
from loremd.core.links import refresh_links, space_resolver, wikilink
from loremd.core.models import Frontmatter, Memory, MemoryType
from loremd.core.sync import CONFLICT_COPY, CONFLICT_OF, merge_conflicted

NOW = datetime(2026, 10, 14, 10, 42, tzinfo=UTC)


def make(memory_id: str, path: str, memory_type: MemoryType = MemoryType.DECISION, **fm) -> Memory:
    return Memory(
        frontmatter=Frontmatter(
            id=memory_id, type=memory_type, title="T", created=NOW, updated=NOW, **fm
        ),
        content="body",
        space="product",
        path=path,
    )


OLD_ID = "01JA8KZ3M9X2QH7R4T6VAAAAAA"
NEW_ID = "01JA8KZ3M9X2QH7R4T6VBBBBBB"
RULE_ID = "01JA8KZ3M9X2QH7R4T6VCCCCCC"


def test_wikilink_drops_the_extension() -> None:
    assert wikilink("decisions/api-stack-abcdef.md") == "[[decisions/api-stack-abcdef]]"


def test_written_files_link_to_the_memories_their_ids_point_to(tmp_path: Path) -> None:
    old = make(OLD_ID, "decisions/api-stack-aaaaaa.md")
    rule = make(RULE_ID, "rules/no-secrets-cccccc.md", MemoryType.RULE)
    frontmatter.write_file(tmp_path / old.path, old)
    frontmatter.write_file(tmp_path / rule.path, rule)

    new = make(NEW_ID, "decisions/api-stack-v2-bbbbbb.md", supersedes=OLD_ID)
    frontmatter.write_file(tmp_path / new.path, new)
    handoff = make(
        "01JA8KZ3M9X2QH7R4T6VDDDDDD",
        "handoffs/session-dddddd.md",
        MemoryType.HANDOFF,
        sources=[RULE_ID, "01JA8KZ3M9X2QH7R4T6VZZZZZZ"],
    )
    frontmatter.write_file(tmp_path / handoff.path, handoff)

    on_disk = frontmatter.read_file(tmp_path / new.path, space="product", relative_path=new.path)
    assert on_disk.frontmatter.extra("supersedes_link") == "[[decisions/api-stack-aaaaaa]]"
    text = (tmp_path / handoff.path).read_text()
    # Unknown ids get no link; the ids themselves stay untouched.
    assert "source_links:\n- '[[rules/no-secrets-cccccc]]'\n" in text
    assert "ZZZZZZ" in text and "zzzzzz" not in text
    # Links sit right after their id field.
    lines = (tmp_path / new.path).read_text().splitlines()
    assert lines.index("supersedes_link: '[[decisions/api-stack-aaaaaa]]'") == (
        lines.index(f"supersedes: {OLD_ID}") + 1
    )


def test_a_merge_links_every_memory_it_retires(tmp_path: Path) -> None:
    old = make(OLD_ID, "decisions/api-stack-aaaaaa.md")
    rule = make(RULE_ID, "rules/no-secrets-cccccc.md", MemoryType.RULE)
    frontmatter.write_file(tmp_path / old.path, old)
    frontmatter.write_file(tmp_path / rule.path, rule)

    merged = make(NEW_ID, "decisions/api-stack-v2-bbbbbb.md", supersedes=OLD_ID, merges=[RULE_ID])
    frontmatter.write_file(tmp_path / merged.path, merged)

    lines = (tmp_path / merged.path).read_text().splitlines()
    assert lines[lines.index("merge_links:") + 1] == "- '[[rules/no-secrets-cccccc]]'"
    assert lines.index("merge_links:") > lines.index("merges:")


def test_a_link_is_dropped_when_its_id_goes_away(tmp_path: Path) -> None:
    old = make(OLD_ID, "decisions/api-stack-aaaaaa.md")
    frontmatter.write_file(tmp_path / old.path, old)
    new = make(NEW_ID, "decisions/api-stack-v2-bbbbbb.md", supersedes=OLD_ID)
    frontmatter.write_file(tmp_path / new.path, new)

    new.frontmatter.supersedes = None
    frontmatter.write_file(tmp_path / new.path, new)

    assert "supersedes_link" not in (tmp_path / new.path).read_text()


def test_the_resolver_checks_the_id_not_only_the_suffix(tmp_path: Path) -> None:
    impostor = make("01JA8KZ3M9X2QH7R4T6WAAAAAA", "decisions/other-aaaaaa.md")
    frontmatter.write_file(tmp_path / impostor.path, impostor)

    assert space_resolver(tmp_path)(OLD_ID) is None


def test_refresh_links_is_idempotent(tmp_path: Path) -> None:
    old = make(OLD_ID, "decisions/api-stack-aaaaaa.md")
    frontmatter.write_file(tmp_path / old.path, old)
    new = make(NEW_ID, "decisions/api-stack-v2-bbbbbb.md", supersedes=OLD_ID)
    resolve = space_resolver(tmp_path)

    refresh_links(new, resolve)
    first = frontmatter.render(new)
    refresh_links(new, resolve)

    assert frontmatter.render(new) == first


def test_conflict_versions_link_to_each_other() -> None:
    path = "decisions/api-stack-aaaaaa.md"
    ours = frontmatter.render(make(OLD_ID, path))
    theirs_memory = make(OLD_ID, path)
    theirs_memory.content = "changed by a human"
    merged = merge_conflicted(path, ours, frontmatter.render(theirs_memory), space="product")

    copy_path = next(p for p in merged.writes if p != path)
    remote = frontmatter.parse(merged.writes[path], space="product", path=path)
    copy = frontmatter.parse(merged.writes[copy_path], space="product", path=copy_path)
    assert remote.frontmatter.extra(CONFLICT_COPY) == copy.id
    assert remote.frontmatter.extra("conflict_copy_link") == wikilink(copy_path)
    assert copy.frontmatter.extra(CONFLICT_OF) == remote.id
    assert copy.frontmatter.extra("conflict_of_link") == wikilink(path)
    assert copy.frontmatter.extra("conflict_copy_link") is None
