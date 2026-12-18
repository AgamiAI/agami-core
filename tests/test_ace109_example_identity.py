"""A curated example keeps the same id across deploys, and the caller can see it (ACE-109).

The `id` column existed and was worthless: absent an authored id the seed minted a uuid4, nothing
wrote it back, so the next deploy minted a different one for the same example. Here the id is
*derived* from the example's own content, which is stable by construction and needs no coordination.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("pydantic")

import model_store  # noqa: E402
from store import Store  # noqa: E402

QUESTION = "how many active assets"
SQL = "SELECT count(*) FROM assets WHERE status = 'active'"


def _store(tmp_path, name: str = "agami.db") -> Store:
    s = Store.connect("sqlite://" + str(tmp_path / name))
    s.run_migrations()
    return s


def _ids(store: Store, datasource: str = "main") -> list[str]:
    rows = store.query(
        "SELECT id FROM prompt_example WHERE datasource = ? ORDER BY id", (datasource,)
    )
    return [r["id"] for r in rows]


# --- the derivation ---------------------------------------------------------------------------


def test_the_id_is_pinned_to_its_construction():
    """A golden constant, not a round-trip: the whole point of the id is that it is the same one
    next release, so the test that matters is the one that fails when someone 'improves' the hash."""
    assert model_store.example_id({"question": QUESTION, "sql": SQL}) == "88e825e75112"


def test_each_part_is_nul_terminated_so_the_split_cannot_be_ambiguous():
    """Joining instead of terminating would collapse these two onto one id."""
    assert model_store.example_id({"question": "ab", "sql": "c"}) != model_store.example_id(
        {"question": "a", "sql": "bc"}
    )


@pytest.mark.parametrize("key", ["question", "sql"])
def test_editing_the_question_or_the_sql_moves_the_id(key):
    base = {"question": QUESTION, "sql": SQL}
    edited = {**base, key: base[key] + " -- reworked"}
    assert model_store.example_id(edited) != model_store.example_id(base)


@pytest.mark.parametrize("key", ["notes", "tables", "columns", "status", "metric", "source"])
def test_metadata_edits_leave_the_id_alone(key):
    """Curation churn — retagging, a note, a status flip — is not a different example."""
    base = {"question": QUESTION, "sql": SQL}
    assert model_store.example_id({**base, key: "anything at all"}) == model_store.example_id(base)


def test_the_id_is_byte_exact_so_whitespace_is_a_difference():
    """No strip, no case-fold: a normalizer is a second thing that can disagree."""
    assert model_store.example_id(
        {"question": QUESTION + " ", "sql": SQL}
    ) != model_store.example_id({"question": QUESTION, "sql": SQL})


def test_an_example_missing_its_sql_still_derives_an_id():
    """Malformed items already reach the seed — `test_malformed_examples_file_is_skipped_not_fatal`
    is the file-level guard, not an item-level one."""
    assert len(model_store.example_id({"question": QUESTION})) == 12


def test_the_id_is_twelve_hex_characters():
    ex_id = model_store.example_id({"question": QUESTION, "sql": SQL})
    assert len(ex_id) == 12 and all(c in "0123456789abcdef" for c in ex_id)


# --- the seed ---------------------------------------------------------------------------------


def test_two_databases_get_the_same_ids(tmp_path):
    """The property the minted uuid4 could never have: seed the same library twice, get the same
    identities — no shared state, no write-back, no coordination."""
    examples = [
        {"area": "sales", "question": f"question {i}", "sql": f"SELECT {i}"} for i in range(5)
    ]
    first, second = _store(tmp_path, "a.db"), _store(tmp_path, "b.db")
    model_store.write_examples(first, "main", examples)
    model_store.write_examples(second, "main", examples)
    assert _ids(first) == _ids(second)
    first.close()
    second.close()


def test_reseeding_the_same_library_keeps_every_id(tmp_path):
    examples = [{"area": "sales", "question": QUESTION, "sql": SQL}]
    s = _store(tmp_path)
    model_store.write_examples(s, "main", examples)
    before = _ids(s)
    model_store.write_examples(s, "main", examples)
    assert _ids(s) == before
    s.close()


def test_an_authored_id_wins_verbatim(tmp_path):
    """The existing escape hatch is untouched — derivation is only the fallback."""
    s = _store(tmp_path)
    model_store.write_examples(
        s, "main", [{"area": "sales", "id": "hand-written", "question": QUESTION, "sql": SQL}]
    )
    assert _ids(s) == ["hand-written"]
    s.close()


def test_an_authored_id_of_zero_still_wins(tmp_path):
    """`0` is a legal id and a falsy one. YAML parses an unquoted `id: 0` as an int, so a truthiness
    check reads it as absent and derives over it — and a numbered library starts at exactly this
    value. The failure is silent: the example keeps working, under an id its author did not choose."""
    s = _store(tmp_path)
    model_store.write_examples(
        s, "main", [{"area": "sales", "id": 0, "question": QUESTION, "sql": SQL}]
    )
    assert _ids(s) == ["0"]
    s.close()


@pytest.mark.parametrize("empty", [None, ""])
def test_an_id_that_names_nothing_is_treated_as_absent(tmp_path, empty):
    """The other half, and the reason the check is not simply `is not None`: a key present but empty
    names no example, so derivation is the right answer rather than an id of ""."""
    s = _store(tmp_path)
    model_store.write_examples(
        s, "main", [{"area": "sales", "id": empty, "question": QUESTION, "sql": SQL}]
    )
    assert _ids(s) == [model_store.example_id({"question": QUESTION, "sql": SQL})]
    s.close()


# --- an authored id across edits (#379) -------------------------------------------------------

AUTHORED = {"area": "sales", "id": "hand-written", "question": QUESTION, "sql": SQL}


def test_an_authored_id_already_seeded_survives_a_reseed(tmp_path):
    """A store seeded before the fix holds the authored id on the row and in the doc; re-seeding the
    same file keeps it, so upgrading moves no id."""
    s = _store(tmp_path)
    s.execute(
        "INSERT INTO prompt_example (org_id, datasource, area, id, question, doc) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("local", "main", "sales", "hand-written", QUESTION, json.dumps(AUTHORED)),
    )
    s.commit()
    model_store.write_examples(s, "main", [AUTHORED])
    assert _ids(s) == ["hand-written"]
    s.close()


@pytest.mark.parametrize("key", ["question", "sql"])
def test_an_edit_to_the_content_moves_an_authored_id_to_the_derived_one(tmp_path, key):
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    edited = {**AUTHORED, key: AUTHORED[key] + " -- reworked"}
    model_store.write_examples(s, "main", [edited])
    assert _ids(s) == [model_store.example_id(edited)]
    # and it stays there on the next re-seed of the same file
    model_store.write_examples(s, "main", [edited])
    assert _ids(s) == [model_store.example_id(edited)]
    s.close()


def test_a_metadata_edit_keeps_the_authored_id(tmp_path):
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    model_store.write_examples(
        s, "main", [{**AUTHORED, "tables": ["assets"], "status": "confirmed"}]
    )
    assert _ids(s) == ["hand-written"]
    s.close()


def test_reverting_an_edit_does_not_give_the_authored_id_back(tmp_path):
    """A client that read the edited version may still hold an id; one that read the first version
    holds `hand-written`. Neither may name what the example says now without a re-read, so the
    reverted example gets its derived id rather than the authored one again."""
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    edited = {**AUTHORED, "sql": SQL + " AND 1 = 1"}
    model_store.write_examples(s, "main", [edited])
    model_store.write_examples(s, "main", [AUTHORED])
    assert _ids(s) == [model_store.example_id(AUTHORED)]
    s.close()


def test_the_doc_keeps_the_authored_id_and_the_column_wins_on_read(tmp_path):
    """The stored doc is the example as written, which is how the next seed finds the authored id;
    the id served is the column's."""
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    edited = {**AUTHORED, "sql": SQL + " AND 1 = 1"}
    model_store.write_examples(s, "main", [edited])
    row = s.query("SELECT id, doc FROM prompt_example WHERE datasource = ?", ("main",))[0]
    assert json.loads(row["doc"])["id"] == "hand-written"
    assert (
        model_store.select_examples(s, "main")[0]["id"]
        == row["id"]
        == model_store.example_id(edited)
    )
    s.close()


def test_an_authored_id_is_tracked_per_org_and_datasource(tmp_path):
    """Another datasource's history is not this one's: the same authored id seeded fresh elsewhere
    is kept verbatim."""
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    model_store.write_examples(s, "main", [{**AUTHORED, "sql": SQL + " AND 1 = 1"}])
    model_store.write_examples(s, "other", [{**AUTHORED, "sql": SQL + " AND 1 = 1"}])
    assert _ids(s, "other") == ["hand-written"]
    s.close()


def test_a_removed_example_readded_with_edited_content_does_not_get_the_authored_id(tmp_path):
    """The history outlives the row: an example dropped from the file and brought back with
    different content is still an edit of the one `hand-written` named."""
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    model_store.write_examples(s, "main", [])
    edited = {**AUTHORED, "sql": SQL + " AND 1 = 1"}
    model_store.write_examples(s, "main", [edited])
    assert _ids(s) == [model_store.example_id(edited)]
    assert model_store.example_by_id(s, datasource="main", example_id="hand-written") is None
    s.close()


def test_a_removed_example_readded_unchanged_keeps_the_authored_id(tmp_path):
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [AUTHORED])
    model_store.write_examples(s, "main", [])
    model_store.write_examples(s, "main", [AUTHORED])
    assert _ids(s) == ["hand-written"]
    s.close()


def test_a_retired_id_stays_retired_after_its_example_dedups_away(tmp_path):
    """An edit that makes the authored example equal to an earlier un-authored one dedups it away,
    so no row remembers the authored id. A plain re-seed must not hand it out again."""
    s = _store(tmp_path)
    plain = {"area": "sales", "question": "how many regions", "sql": SQL}
    model_store.write_examples(s, "main", [plain, AUTHORED])
    assert set(_ids(s)) == {"hand-written", model_store.example_id(plain)}
    duplicate = {**AUTHORED, "question": plain["question"]}
    for _ in range(2):
        model_store.write_examples(s, "main", [plain, duplicate])
        assert _ids(s) == [model_store.example_id(plain)]
    assert model_store.example_by_id(s, datasource="main", example_id="hand-written") is None
    s.close()


def test_duplicate_authored_ids_stay_first_wins_across_reseeds(tmp_path):
    """Two different examples carrying one authored id: the first is served under it and the second
    is skipped, on the first seed and on every plain re-seed after it."""
    s = _store(tmp_path)
    second = {"area": "assets", "id": "hand-written", "question": "how many regions", "sql": SQL}
    for _ in range(3):
        model_store.write_examples(s, "main", [AUTHORED, second])
        assert _ids(s) == ["hand-written"]
        assert model_store.example_by_id(s, datasource="main", example_id="hand-written")[
            "question"
        ] == QUESTION
    s.close()


def test_one_example_in_two_areas_is_one_row_not_a_crash(tmp_path):
    """`area` is not in the primary key and is deliberately not in the hash, so the same example
    filed under two subject areas now collapses to one id. A bare INSERT would raise here and take
    the whole deploy down; first-wins dedup is what makes that a no-op instead."""
    s = _store(tmp_path)
    model_store.write_examples(
        s,
        "main",
        [
            {"area": "sales", "question": QUESTION, "sql": SQL},
            {"area": "assets", "question": QUESTION, "sql": SQL},
        ],
    )
    rows = s.query("SELECT area FROM prompt_example WHERE datasource = ?", ("main",))
    assert len(rows) == 1
    assert rows[0]["area"] == "sales"  # first wins, so the surviving row is stable across deploys
    s.close()


def test_examples_that_differ_only_by_area_are_still_two_rows(tmp_path):
    """The dedup keys on the id, not on carelessness — different content stays distinct."""
    s = _store(tmp_path)
    model_store.write_examples(
        s,
        "main",
        [
            {"area": "sales", "question": QUESTION, "sql": SQL},
            {"area": "assets", "question": "how many regions", "sql": SQL},
        ],
    )
    assert len(_ids(s)) == 2
    s.close()


# --- the read ---------------------------------------------------------------------------------


def test_select_examples_returns_the_id_on_every_example(tmp_path):
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [{"area": "sales", "question": QUESTION, "sql": SQL}])
    out = model_store.select_examples(s, "main")
    assert out[0]["id"] == model_store.example_id({"question": QUESTION, "sql": SQL})
    assert out[0]["question"] == QUESTION  # the rest of the doc still rides along
    s.close()


def test_example_by_id_round_trips_a_served_id(tmp_path):
    """The derivation is one-way, so this is the only way a caller holding an id gets back to the
    example it names."""
    s = _store(tmp_path)
    model_store.write_examples(
        s, "main", [{"area": "sales", "question": QUESTION, "sql": SQL, "tables": ["assets"]}]
    )
    served = model_store.select_examples(s, "main")[0]
    found = model_store.example_by_id(s, datasource="main", example_id=served["id"])
    assert found == served
    assert found["tables"] == ["assets"]  # the tagged tables a consumer checks the SQL against
    s.close()


def test_example_by_id_is_none_for_an_id_that_was_never_seeded(tmp_path):
    s = _store(tmp_path)
    model_store.write_examples(s, "main", [{"question": QUESTION, "sql": SQL}])
    assert model_store.example_by_id(s, datasource="main", example_id="0" * 12) is None
    s.close()


def test_example_by_id_does_not_cross_datasource_or_org(tmp_path):
    """Scoped like every other read in the module — an id is only an identity within its org and
    datasource, and the same curated example imported elsewhere derives the same 12 characters."""
    s = _store(tmp_path)
    example = {"question": QUESTION, "sql": SQL}
    model_store.write_examples(s, "other", [example])
    model_store.write_examples(s, "main", [example], "another-org")
    ex_id = model_store.example_id(example)

    assert model_store.example_by_id(s, datasource="other", example_id=ex_id) is not None
    assert model_store.example_by_id(s, datasource="main", example_id=ex_id) is None
    assert (
        model_store.example_by_id(s, org_id="another-org", datasource="main", example_id=ex_id)
        is not None
    )
    s.close()


def test_the_column_wins_over_an_id_inside_the_doc(tmp_path):
    """`write_examples` writes the two in agreement, so only a row inserted behind its back can tell
    them apart — and the column has to win, because it is the value `example_by_id` matches on. Both
    reads must agree, or an id taken off one would not resolve through the other."""
    s = _store(tmp_path)
    s.execute(
        "INSERT INTO prompt_example (org_id, datasource, area, id, question, doc) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            model_store.DEFAULT_ORG,
            "main",
            "sales",
            "the-column",
            QUESTION,
            json.dumps({"id": "stale-in-the-doc", "question": QUESTION, "sql": SQL}),
        ),
    )
    s.commit()

    assert model_store.select_examples(s, "main")[0]["id"] == "the-column"
    found = model_store.example_by_id(s, datasource="main", example_id="the-column")
    assert found is not None and found["id"] == "the-column"
    s.close()
