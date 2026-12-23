-- What each curator-authored example id has named, kept apart from the served rows (#379).
--
-- `execute_sql` accepts a claim on an example by its id alone, so an authored id may only ever name
-- the content it was first served with. Each deploy deletes and re-inserts `prompt_example`, so the
-- rows cannot carry that history: an example removed from the file, or deduplicated away, takes it
-- with it, and the next seed would hand the authored id out again for different content.
--
--   authored_id   the `id` written into the example file
--   content_id    the content-derived id (`model_store.example_id`) of the example it first named
--   retired       1 once that content changed: from then on the example is served under its
--                 content-derived id, and the authored id is never served again
--
-- Never read at serving time; only `model_store.write_examples` reads and writes it.
--
-- Forward-only and portable (SQLite + Postgres): TEXT/INTEGER only, no defaults the app relies on.
CREATE TABLE prompt_example_authored_id (
    org_id      TEXT NOT NULL,
    datasource  TEXT NOT NULL,
    authored_id TEXT NOT NULL,
    content_id  TEXT NOT NULL,
    retired     INTEGER NOT NULL,
    PRIMARY KEY (org_id, datasource, authored_id)
);
