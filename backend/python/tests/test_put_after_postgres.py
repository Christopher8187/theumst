"""Opt-in real PostgreSQL checks of put-after placement (30 November 2026): migration 019, the upload's
refusals and put_after_count, the stored placement, the game's whole-book read, the Web Demo's read and
the agents' graph routes.

Set THEUMST_PUT_AFTER_DB_TESTS=1 with LOCAL loopback database settings and a PostgreSQL account that may
create a database. The fixtures build UUID-named databases from schema.sql and drop them afterwards; the
configured database is untouched. Books arrive through the master-key Whole-book upload and single-object
submission, and are read through /api/game with a regular key and through the Web Demo's route with a
session, so the queries, the lock and the transactions are PostgreSQL's own. Migration 019 runs through
the reviewed runner on a database as 0.0.20 left it. No book has embeddings, so nothing reaches Qdrant.
"""
from __future__ import annotations

import io
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import database, reviewed_migrations
from app.main import create_app
from app.services import book_read
from app.services.book_ingestion import _upsert_book, _upsert_objects, _upsert_sections
from scripts import build_book_reads
from test_book_read_postgres import (account, archive, disposable_database, game_key, game_row, ids_by_key, sql_all,
                                     sql_one, stored_row)

pytestmark = pytest.mark.skipif(
    os.getenv("THEUMST_PUT_AFTER_DB_TESTS") != "1", reason="Explicit isolated PostgreSQL acceptance only"
)

BACKUP = "0" * 64
PRINTED = ["thm-a", "def-b", "thm-c", "ex-1", "ex-2", "ex-3", "ex-4"]
POINTERS = {"ex-1": "thm-a", "ex-2": "ex-1", "ex-3": "thm-c"}
PLACED = ["thm-a", "ex-1", "ex-2", "def-b", "thm-c", "ex-3", "ex-4"]
# The same book with two hints (type advice, 30 November 2026): hint-1 printed between the parts ex-1 and ex-2
# of one question and read after ex-1, before ex-2, which names ex-1 too; hint-4 read after ex-4, which stays
# where it is printed.
HINTED = ["thm-a", "def-b", "thm-c", "ex-1", "hint-1", "ex-2", "ex-3", "ex-4", "hint-4"]
HINTS = {"ex-1": "thm-a", "hint-1": "ex-1", "ex-2": "ex-1", "ex-3": "thm-c", "hint-4": "ex-4"}
HINTED_PLACED = ["thm-a", "ex-1", "hint-1", "ex-2", "def-b", "thm-c", "ex-3", "ex-4", "hint-4"]


def manifest(book_key, pointers=POINTERS, *, objects=None, printed=PRINTED):
    """A shown book of two sections: s1 holds two theorems and a definition, s2 four exercises printed after
    them, three of which the pointers put after objects of s1 (ex-2 through ex-1). def-b and ex-1 share a
    crystal; ex-1, thm-c and ex-4 use thm-a."""
    if objects is None:
        objects = []
        for place, key in enumerate(printed, 1):
            metadata = {"order": [place]}
            if key in pointers:
                metadata["put_after"] = pointers[key]
            item = {"source_key": key, "section_source_key": "s1" if place <= 3 else "s2",
                    "type": {"thm": "theorem", "def": "definition", "ex": "exercise",
                             "hint": "advice"}[key.split("-")[0]],
                    "label": key.upper(), "statement": f"Statement {key}.", "source_metadata": metadata}
            if key in ("def-b", "ex-1"):
                item["crystal_source_key"] = f"{book_key}-shared"
            objects.append(item)
    keys = [item["source_key"] for item in objects]
    return {
        "schema_version": 2,
        "book": {"source_key": book_key, "title": f"Placement {book_key}", "metadata": {"demo": True}},
        "sections": [{"source_key": "s1", "section_number": "001", "section_name": "1 Spaces"},
                     {"source_key": "s2", "section_number": "002", "section_name": "2 Exercises"}],
        "objects": objects,
        "embeddings": [],
        "images": [],
        "knowledge_graph": {
            "contract_version": 1, "graph_revision": "r1",
            "nodes": [{"knowledge_id": f"k-{key}", "object_source_key": key,
                       "graph_role": "assessment" if key.startswith("ex-") else
                       "support" if key.startswith("hint-") else "backbone"} for key in keys],
            "relations": [{"source_knowledge_id": "k-thm-a", "target_knowledge_id": f"k-{key}",
                           "relation_type": "dependency"} for key in ("thm-c", "ex-1", "ex-4") if key in keys],
        },
    }


def post(client, publisher, data):
    return client.post("/api/v1/books/ingest-archive", headers=publisher["key"],
                       files={"archive": ("book.zip", archive(data), "application/zip")})


def upload(client, publisher, data):
    response = post(client, publisher, data)
    assert response.status_code == 201, response.text
    return response.json()


def placement(grimoire_id):
    """{source_key: (placed_order, placed_section_id, section_id)} for the book's objects."""
    rows = sql_all(
        "SELECT k.source_key, k.placed_order, k.placed_section_id, k.section_id FROM knowledge k "
        "JOIN section s ON s.section_id = k.section_id WHERE s.grimoire_id = %s", (grimoire_id,))
    return {row["source_key"]: (row["placed_order"], row["placed_section_id"], row["section_id"]) for row in rows}


def section_ids(grimoire_id):
    rows = sql_all("SELECT source_key, section_id FROM section WHERE grimoire_id = %s", (grimoire_id,))
    return {row["source_key"]: row["section_id"] for row in rows}


# --- migration 019 -------------------------------------------------------------------------------------

def columns():
    return sql_all(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'knowledge' AND column_name IN ('placed_order', 'placed_section_id') ORDER BY 1")


def test_019_applies_alone_on_a_database_as_0_0_20_left_it_and_changes_no_row():
    with disposable_database("theumst_put_after_019"):
        fresh = columns()
        with database.transaction() as (_, cur):
            # The database as 0.0.20 left it, holding a demo book.
            cur.execute("ALTER TABLE knowledge DROP COLUMN placed_order, DROP COLUMN placed_section_id")
            grimoire_id, language_id = _upsert_book(cur, {"source_key": "kept", "title": "Kept",
                                                          "metadata": {"demo": True}})
            sections = _upsert_sections(cur, grimoire_id, language_id, [{"source_key": "one", "section_number": "1"}])
            _upsert_objects(cur, grimoire_id=grimoire_id, language_id=language_id, sections=sections,
                            objects=[{"source_key": "a", "section_source_key": "one", "type": "theorem",
                                      "statement": "A"},
                                     {"source_key": "e", "section_source_key": "one", "type": "exercise",
                                      "statement": "E", "source_metadata": {"put_after": "a"}}])
        before = sql_all("SELECT * FROM knowledge ORDER BY knowledge_id")
        with pytest.raises(reviewed_migrations.MigrationSafetyError, match="put_after_placement_v1"):
            reviewed_migrations.assert_database_schema_ready()

        first = reviewed_migrations.apply_reviewed_migrations(backup_sha256=BACKUP)
        actions = {entry["migration"]: entry["action"] for entry in first["migrations"]}
        assert actions.pop("put_after_placement_v1") == "applied"
        assert set(actions.values()) == {"already_applied"}
        reviewed_migrations.assert_database_schema_ready()
        assert columns() == fresh
        after = sql_all("SELECT * FROM knowledge ORDER BY knowledge_id")
        # every row as it was, with the two new columns NULL: no backfill, not even of a stored put_after
        assert [{k: v for k, v in row.items() if not k.startswith("placed_")} for row in after] == before
        assert {(row["placed_order"], row["placed_section_id"]) for row in after} == {(None, None)}

        source = next(path for migration, path in reviewed_migrations.validated_migration_sources()
                      if migration.key == "put_after_placement_v1")
        for _ in range(2):
            with database.transaction() as (_, cur):
                cur.execute(source.read_text(encoding="utf-8"))  # it can run again
        assert columns() == fresh
        again = reviewed_migrations.apply_reviewed_migrations(backup_sha256=BACKUP)
        assert {entry["action"] for entry in again["migrations"]} == {"already_applied"}

        # The deploy's manual run of build_book_reads stores the placement of a book that already holds one.
        assert build_book_reads.run(out=io.StringIO()) == 0
        stored = placement(grimoire_id)
        assert stored["a"][0] == 1 and stored["e"][0] == 2 and stored["e"][1] == stored["e"][2]
    assert [(column["column_name"], column["data_type"], column["is_nullable"], column["column_default"])
            for column in fresh] == [("placed_order", "integer", "YES", None),
                                     ("placed_section_id", "integer", "YES", None)]


# --- through the application ------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def application():
    with disposable_database("theumst_put_after_test"):
        yield create_app(initialize_services=False)


@pytest.fixture(scope="module")
def client(application):
    return TestClient(application)


@pytest.fixture(scope="module")
def publisher(application):
    return account("superadmin")


@pytest.fixture(scope="module")
def reader(application):
    return account("betatester")


@pytest.fixture(scope="module")
def player(reader):
    return game_key(reader)


def game_book(client, player, grimoire_id):
    response = client.get(f"/api/game/grimoires/{grimoire_id}/book", headers=player["headers"])
    assert response.status_code == 200, response.text
    return response.json()


def web_book(client, reader, grimoire_id):
    response = client.get(f"/api/demo/grimoires/{grimoire_id}/book-read", headers=reader["cookie"])
    assert response.status_code == 200, response.text
    return response.json()


def graph(client, player, route, **params):
    response = client.get(f"/api/game/graph/{route}", params=params, headers=player["headers"])
    assert response.status_code == 200, response.text
    return response.json()


def test_an_upload_with_put_after_stores_the_placement_and_the_game_reads_it(client, publisher, player, reader):
    receipt = upload(client, publisher, manifest(f"placed-{uuid4().hex[:6]}"))
    grimoire_id = receipt["grimoire_id"]
    assert receipt["put_after_count"] == 3
    ids, sections = ids_by_key(grimoire_id), section_ids(grimoire_id)
    stored = placement(grimoire_id)
    assert {key: stored[key][0] for key in PRINTED} == {key: place for place, key in enumerate(PLACED, 1)}
    assert {key: stored[key][1] for key in PRINTED} == {
        key: sections["s1"] if key in POINTERS else None for key in PRINTED}
    assert {key: stored[key][2] for key in PRINTED} == {  # the printed section stays
        key: sections["s1"] if key in ("thm-a", "def-b", "thm-c") else sections["s2"] for key in PRINTED}
    metadata = {row["source_key"]: row["m"] for row in sql_all(
        "SELECT k.source_key, k.source_metadata AS m FROM knowledge k JOIN section s ON s.section_id = k.section_id "
        "WHERE s.grimoire_id = %s", (grimoire_id,))}
    assert metadata["ex-1"] == {"order": [4], "put_after": "thm-a"}  # stored as sent

    game = game_book(client, player, grimoire_id)
    assert game["version"] == game_row(grimoire_id)["version"] == receipt["book_game_read"]["version"]
    assert [item["id"] for item in game["objects"]] == [ids[key] for key in PLACED]
    by_key = {item["source_key"]: item for item in game["objects"]}
    assert {key: by_key[key].get("put_after") for key in PRINTED} == {
        key: ids[POINTERS[key]] if key in POINTERS else None for key in PRINTED}
    assert {key: "put_after" in by_key[key] for key in PRINTED} == {key: key in POINTERS for key in PRINTED}
    assert by_key["ex-1"]["section_id"] == sections["s2"]  # printed, in the game's read
    [crystal] = game["crystals"]
    assert crystal["members"] == [ids["ex-1"], ids["def-b"]]

    web = web_book(client, reader, grimoire_id)
    assert [item["id"] for item in web["objects"]] == [ids[key] for key in PRINTED]
    assert all("put_after" not in item for item in web["objects"])
    assert web["crystals"][0]["members"] == [ids["def-b"], ids["ex-1"]]


def test_a_re_upload_without_put_after_clears_the_placement_and_keeps_the_web_demos_read(
        client, publisher, player, reader):
    key = f"cleared-{uuid4().hex[:6]}"
    first = upload(client, publisher, manifest(key))
    grimoire_id = first["grimoire_id"]
    web = stored_row(grimoire_id)["version"]
    again = upload(client, publisher, manifest(key, pointers={}))
    assert again["grimoire_id"] == grimoire_id and again["put_after_count"] == 0
    assert {value[:2] for value in placement(grimoire_id).values()} == {(None, None)}
    # the Web Demo's read never saw the pointers: the same version with them and without them
    assert again["book_read"]["version"] == stored_row(grimoire_id)["version"] == web == first["book_read"]["version"]
    assert web_book(client, reader, grimoire_id)["version"] == web
    game = game_book(client, player, grimoire_id)
    ids = ids_by_key(grimoire_id)
    assert [item["id"] for item in game["objects"]] == [ids[key] for key in PRINTED]
    assert all("put_after" not in item for item in game["objects"])
    assert game["version"] != first["book_game_read"]["version"]
    # what is stored is what a fresh build of the book as it now stands gives
    with database.transaction() as (_, cur):
        assert book_read.build_game(cur, grimoire_id).version == game["version"]
    graph_ex1 = graph(client, player, "object", knowledge_id=ids["ex-1"])["object"]
    assert graph_ex1["section_id"] == section_ids(grimoire_id)["s2"] and graph_ex1["position"] == 4


REFUSED = [
    ({"ex-1": ""}, "ex-1", "not_text"),
    ({"ex-1": 3}, "ex-1", "not_text"),
    ({"thm-c": "thm-a"}, "thm-c", "wrong_type"),
    ({"def-b": "thm-a"}, "def-b", "wrong_type"),
    ({"ex-1": "ex-1"}, "ex-1", "itself"),
    ({"ex-1": "thm-z"}, "ex-1", "unknown_object"),
    ({"ex-1": "ex-2", "ex-2": "ex-3", "ex-3": "ex-1"}, "ex-1", "circle"),
]


@pytest.mark.parametrize(("pointers", "source_key", "rule"), REFUSED)
def test_a_broken_put_after_refuses_the_whole_upload_and_stores_nothing(client, publisher, pointers, source_key, rule):
    key = f"refused-{uuid4().hex[:6]}"
    response = post(client, publisher, manifest(key, pointers))
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert (detail["code"], detail["source_key"], detail["rule"]) == ("put_after_invalid", source_key, rule)
    assert detail["message"].startswith(f"Object {source_key!r}")
    assert sql_one("SELECT count(*) AS n FROM grimoire WHERE source_key = %s", (key,))["n"] == 0


def test_two_objects_holding_the_key_named_refuse_the_upload(client, publisher):
    data = manifest(f"twice-{uuid4().hex[:6]}")
    data["objects"].append({"source_key": "thm-a", "section_source_key": "s2", "type": "remark", "statement": "Again.",
                            "source_metadata": {"order": [8]}})
    data["knowledge_graph"]["nodes"].append({"knowledge_id": "k-thm-a-again", "object_source_key": "thm-a",
                                             "graph_role": "backbone"})
    response = post(client, publisher, data)
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "put_after_invalid", "source_key": "ex-1", "rule": "ambiguous_object",
        "message": "Object 'ex-1': source_metadata.put_after names 'thm-a', which 2 objects of this upload hold"}


def test_a_refused_re_upload_leaves_the_stored_book_as_it_was(client, publisher):
    key = f"kept-{uuid4().hex[:6]}"
    grimoire_id = upload(client, publisher, manifest(key))["grimoire_id"]
    before = (placement(grimoire_id), stored_row(grimoire_id)["version"], game_row(grimoire_id)["version"],
              sql_all("SELECT knowledge_id, source_metadata, is_active FROM knowledge ORDER BY 1"))
    assert post(client, publisher, manifest(key, {"ex-4": "nowhere"})).status_code == 422
    assert (placement(grimoire_id), stored_row(grimoire_id)["version"], game_row(grimoire_id)["version"],
            sql_all("SELECT knowledge_id, source_metadata, is_active FROM knowledge ORDER BY 1")) == before


def test_the_graph_routes_read_a_placed_book_in_placed_order_and_section(client, publisher, player):
    grimoire_id = upload(client, publisher, manifest(f"graph-{uuid4().hex[:6]}"))["grimoire_id"]
    ids, sections = ids_by_key(grimoire_id), section_ids(grimoire_id)
    names = {knowledge_id: key for key, knowledge_id in ids.items()}

    shown = graph(client, player, "object", knowledge_id=ids["ex-1"])["object"]
    assert (shown["section_id"], shown["position"], shown["book_count"]) == (sections["s1"], 2, 7)
    assert graph(client, player, "object", knowledge_id=ids["ex-4"])["object"]["section_id"] == sections["s2"]
    section = graph(client, player, "section", knowledge_id=ids["ex-2"])
    assert section["section"]["section_id"] == sections["s1"]
    assert [(names[o["knowledge_id"]], o["position"]) for o in section["objects"]] == [
        ("thm-a", 1), ("ex-1", 2), ("ex-2", 3), ("def-b", 4), ("thm-c", 5), ("ex-3", 6)]
    assert [(names[o["knowledge_id"]], o["position"]) for o in graph(
        client, player, "section", section_id=sections["s2"])["objects"]] == [("ex-4", 7)]
    around = graph(client, player, "around", knowledge_id=ids["def-b"], before=2, after=1)
    assert [names[o["knowledge_id"]] for o in around["before"]] == ["ex-1", "ex-2"]
    assert [names[o["knowledge_id"]] for o in around["after"]] == ["thm-c"] and around["object"]["position"] == 4
    used_by = graph(client, player, "used-by", knowledge_id=ids["thm-a"])
    assert [names[r["knowledge_id"]] for r in used_by["results"]] == ["ex-1", "thm-c", "ex-4"]
    crystal = graph(client, player, "crystal", knowledge_id=ids["def-b"])
    assert [names[m["knowledge_id"]] for m in crystal["members"]] == ["ex-1", "def-b"]
    closure = graph(client, player, "closure", knowledge_id=ids["ex-1"], direction="down")
    assert [names[k] for k in closure["crystals"][0]["reader_members"]] == ["ex-1", "def-b"]
    load = graph(client, player, "object", knowledge_id=ids["thm-a"])
    assert load["object"]["position"] == 1


def test_a_pointer_that_can_no_longer_be_kept_is_left_out_and_nothing_fails(client, publisher, player):
    grimoire_id = upload(client, publisher, manifest(f"inactive-{uuid4().hex[:6]}"))["grimoire_id"]
    ids, sections = ids_by_key(grimoire_id), section_ids(grimoire_id)
    with database.transaction() as (_, cur):
        # thm-c, which ex-3 names, is no longer active; ex-4 holds a pointer that is not text
        cur.execute("UPDATE knowledge SET is_active = false WHERE knowledge_id = %s", (ids["thm-c"],))
        cur.execute("UPDATE knowledge SET source_metadata = source_metadata || '{\"put_after\": 7}'::jsonb "
                    "WHERE knowledge_id = %s", (ids["ex-4"],))
    assert build_book_reads.run([grimoire_id], out=io.StringIO()) == 0
    game = game_book(client, player, grimoire_id)
    names = {knowledge_id: key for key, knowledge_id in ids.items()}
    assert [names[item["id"]] for item in game["objects"]] == ["thm-a", "ex-1", "ex-2", "def-b", "ex-3", "ex-4"]
    by_key = {names[item["id"]]: item for item in game["objects"]}
    assert "put_after" not in by_key["ex-3"] and "put_after" not in by_key["ex-4"]
    assert by_key["ex-2"]["put_after"] == ids["ex-1"]
    stored = placement(grimoire_id)
    assert stored["thm-c"][:2] == (None, None) and stored["ex-3"][:2] == (5, None) and stored["ex-4"][:2] == (6, None)
    shown = graph(client, player, "object", knowledge_id=ids["ex-3"])["object"]
    assert (shown["section_id"], shown["position"]) == (sections["s2"], 5)


def test_a_submission_takes_its_place_at_the_end_of_a_placed_book(client, publisher, player):
    grimoire_id = upload(client, publisher, manifest(f"submit-{uuid4().hex[:6]}"))["grimoire_id"]
    sections = section_ids(grimoire_id)
    response = client.post("/api/v1/knowledge", headers=publisher["key"], json={
        "book": {"grimoire_id": grimoire_id}, "section": {"section_id": sections["s1"]},
        "knowledge": {"type": "remark", "name": "A late remark", "statement": "Note that ..."},
    })
    assert response.status_code == 201, response.text
    added = response.json()["knowledge_id"]
    assert sql_one("SELECT placed_order, placed_section_id FROM knowledge WHERE knowledge_id = %s", (added,)) == {
        "placed_order": 8, "placed_section_id": None}
    assert game_book(client, player, grimoire_id)["objects"][-1]["id"] == added
    shown = graph(client, player, "object", knowledge_id=added)["object"]
    assert (shown["position"], shown["book_count"]) == (8, 8)


# --- hints (type advice, 30 November 2026) ----------------------------------------------------------------

def test_an_upload_with_marked_hints_stores_them_and_the_game_and_graph_read_them_placed(client, publisher, player):
    receipt = upload(client, publisher, manifest(f"hinted-{uuid4().hex[:6]}", HINTS, printed=HINTED))
    grimoire_id = receipt["grimoire_id"]
    assert receipt["put_after_count"] == 5  # the hints counted with the exercises
    ids, sections = ids_by_key(grimoire_id), section_ids(grimoire_id)
    stored = placement(grimoire_id)
    assert {key: stored[key][0] for key in HINTED} == {key: place for place, key in enumerate(HINTED_PLACED, 1)}
    assert {key: stored[key][1] for key in HINTED} == {
        key: None if key not in HINTS else sections["s2"] if key == "hint-4" else sections["s1"] for key in HINTED}
    assert stored["hint-1"][2] == stored["hint-4"][2] == sections["s2"]  # the printed section stays
    stored_metadata = sql_one("SELECT source_metadata AS m FROM knowledge WHERE knowledge_id = %s", (ids["hint-1"],))
    assert stored_metadata["m"] == {"order": [5], "put_after": "ex-1"}  # stored as sent

    game = game_book(client, player, grimoire_id)
    assert game["version"] == game_row(grimoire_id)["version"] == receipt["book_game_read"]["version"]
    assert [item["id"] for item in game["objects"]] == [ids[key] for key in HINTED_PLACED]
    by_key = {item["source_key"]: item for item in game["objects"]}
    assert {key: by_key[key].get("put_after") for key in HINTED} == {
        key: ids[HINTS[key]] if key in HINTS else None for key in HINTED}
    assert {key: "put_after" in by_key[key] for key in HINTED} == {key: key in HINTS for key in HINTED}
    assert (by_key["hint-1"]["type"], by_key["hint-1"]["section_id"]) == ("advice", sections["s2"])  # as printed

    names = {knowledge_id: key for key, knowledge_id in ids.items()}
    shown = graph(client, player, "object", knowledge_id=ids["hint-1"])["object"]
    assert (shown["section_id"], shown["position"], shown["book_count"]) == (sections["s1"], 3, 9)
    section = graph(client, player, "section", knowledge_id=ids["hint-1"])
    assert section["section"]["section_id"] == sections["s1"]
    assert [(names[o["knowledge_id"]], o["position"]) for o in section["objects"]] == [
        ("thm-a", 1), ("ex-1", 2), ("hint-1", 3), ("ex-2", 4), ("def-b", 5), ("thm-c", 6), ("ex-3", 7)]
    around = graph(client, player, "around", knowledge_id=ids["ex-2"], before=2, after=0)
    assert [names[o["knowledge_id"]] for o in around["before"]] == ["ex-1", "hint-1"]
    last = graph(client, player, "object", knowledge_id=ids["hint-4"])["object"]
    assert (last["section_id"], last["position"]) == (sections["s2"], 9)


def test_a_re_upload_without_put_after_clears_a_hints_placement(client, publisher, player):
    book = f"unhinted-{uuid4().hex[:6]}"
    first = upload(client, publisher, manifest(book, HINTS, printed=HINTED))
    grimoire_id = first["grimoire_id"]
    assert first["put_after_count"] == 5 and placement(grimoire_id)["hint-1"][0] == 3
    again = upload(client, publisher, manifest(book, pointers={}, printed=HINTED))
    assert again["grimoire_id"] == grimoire_id and again["put_after_count"] == 0
    assert {value[:2] for value in placement(grimoire_id).values()} == {(None, None)}
    # the Web Demo's row never saw the pointers: the same version with them and without them
    assert again["book_read"]["version"] == first["book_read"]["version"] == stored_row(grimoire_id)["version"]
    ids = ids_by_key(grimoire_id)
    game = game_book(client, player, grimoire_id)
    assert [item["id"] for item in game["objects"]] == [ids[key] for key in HINTED]
    assert all("put_after" not in item for item in game["objects"])
    assert game["version"] != first["book_game_read"]["version"]
    shown = graph(client, player, "object", knowledge_id=ids["hint-1"])["object"]
    assert (shown["section_id"], shown["position"]) == (section_ids(grimoire_id)["s2"], 5)


def test_put_after_on_neither_an_exercise_nor_a_hint_refuses_a_hinted_upload_and_stores_nothing(client, publisher):
    book = f"wrong-{uuid4().hex[:6]}"
    response = post(client, publisher, manifest(book, {**HINTS, "def-b": "thm-a"}, printed=HINTED))
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "put_after_invalid", "source_key": "def-b", "rule": "wrong_type",
        "message": "Object 'def-b' is of type 'definition'; only an exercise or a hint (type advice) may carry "
                   "source_metadata.put_after"}
    assert sql_one("SELECT count(*) AS n FROM grimoire WHERE source_key = %s", (book,))["n"] == 0
