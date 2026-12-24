# Migrations

Numbered `NNNN_slug.sql` files, applied once each, in order, by
`findajob.db.migrate.apply_pending` (`scripts/init_db.py` calls it at every container
start and `findajob.web.restore` calls it after a restore). The schema version lives in
`_meta.schema_version`. Files that do not match `NNNN_slug.sql` (this README) are ignored.

## The rule: a shipped migration is never edited

A migration that has shipped is append-only. A database that already ran it never runs it
again, so an edit changes fresh installs but not live ones, and the two drift apart.
`tests/test_migrations_append_only.py` pins the SHA-256 of every file and fails on any
change. To change the schema, add a new numbered file.

Before #1176, three files were edited to widen a CHECK list and start-up hooks then
rebuilt live tables from the edited text with regular expressions. Those hooks are gone.
Their edit history is in the header of each edited file.

## Numbers

Two files must never share a number, and a number must never be skipped. The runner applies
only versions above the stored one, so a second file with the same number, or a lower number
added later, silently never runs on some databases. The branch that merges second renumbers
its file. `tests/test_migrations_append_only.py` fails on a duplicate or a gap.

## Changing a CHECK, a column type or a column order

SQLite cannot alter these in place. Write one new file that rebuilds the table in
SQLite's documented order. `0014_rebuild_background_tasks.sql` is a worked example, with
an AUTOINCREMENT counter and two indexes.

1. `CREATE TABLE <t>_new (...)` with the full canonical DDL, written out by hand.
2. `INSERT INTO <t>_new (<explicit columns>) SELECT <the same columns> FROM <t>`. Never
   `SELECT *`. A column you leave out is dropped.
3. For an AUTOINCREMENT table, carry the counter over: delete the `_new` row from
   `sqlite_sequence`, then insert the old table's `seq` under the `_new` name. Deleted
   trailing ids otherwise get reused.
4. `DROP TABLE <t>`, then `ALTER TABLE <t>_new RENAME TO <t>`.
5. `CREATE INDEX` for every index. `DROP TABLE` removed the old ones.

Rules for the file:

- **Rename the new table, never the old one.** Since SQLite 3.26 a rename rewrites other
  tables' `REFERENCES` clauses. Renaming the old table away first leaves a child table
  pointing at an alias that is then dropped.
- **No `BEGIN`, `COMMIT` or `PRAGMA`.** The runner wraps each file in a transaction and
  stamps `schema_version` inside it, so a failure rolls the whole file back. The runner
  also turns `foreign_keys` off around the apply pass, checks that it took, and restores
  the caller's setting. A `PRAGMA` inside the transaction is silently ignored.
- **Comments go outside statements.** SQLite stores a comment inside a statement in
  `sqlite_master`.
- **A rebuild of `jobs` recreates its triggers.** `DROP TABLE` removes them without an
  error. `0031_prep_queue.sql` added `prep_queue_leave`; `CREATE TRIGGER` it again after
  the rename.
- **A rebuild of `jobs` recreates its indexes too.** Queries name `idx_jobs_closed`,
  `idx_jobs_archive_batch` and `idx_jobs_scored_by` with `INDEXED BY`, so without them a page fails and is not only slower.
- **A rebuild of `prep_queue` drops `prep_queue_leave` first and recreates it last.** The
  trigger is on `jobs` and names `prep_queue`, so the rename fails while it points at a
  table that is not there.
- **A rebuild of `prep_queue` copies `agreed`.** A queued Redo without it reads as one that may delete drafts.
- **Rebuild unconditionally.** Every database, whether fresh, live, restored from an old
  backup or legacy, runs the same statements. Do not probe for a shape.

Then, in the same change:

- Regenerate the schema snapshot:
  `UPDATE_SCHEMA_SNAPSHOT=1 uv run pytest tests/test_schema_baseline_fresh.py`. Check that
  only the tables you meant to change differ from the previous snapshot.
- Add the new file's SHA-256 to `_PINNED` in `tests/test_migrations_append_only.py`.
- If the change turns an older shape into the canonical one, add that shape to
  `tests/fixtures/_historical_schema_shapes.py` and a convergence test to
  `tests/test_migrations_canonical_shape.py`.
- Add a `### Migration required` entry to `CHANGELOG.md`.

## Editing a comment in a shipped file

A comment-only edit is the one exception, and the pin test still fails on it. Precedents:
`3baa282` (comments in 0003 and 0011) and #1176 (header notes in 0001, 0002, 0005 and 0007).

1. Make the edit. Change comment lines only.
2. Prove `sqlite_master` is unchanged: `executescript` the old text and the new text of the
   whole chain into two `:memory:` databases and compare
   `SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name`.
3. Update that file's hash in `_PINNED` in the same commit and say in the message that the
   edit is comment-only and what you compared.

`.gitattributes` marks `src/findajob/migrations/*.sql` as `-text`, so git never converts
line endings and the pinned hash is the hash of the bytes on disk.
