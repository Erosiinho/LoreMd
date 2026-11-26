-- Clean-up proposals: a replacement can retire several near-duplicates at
-- once (`merges`), and carries the reason an agent gave for it, shown in the
-- review queue (`review_note`). Mirrored from the frontmatter, rebuilt by
-- `loremd reindex`.
ALTER TABLE memory_index ADD COLUMN IF NOT EXISTS merges text[] NOT NULL DEFAULT '{}';
ALTER TABLE memory_index ADD COLUMN IF NOT EXISTS review_note text;
