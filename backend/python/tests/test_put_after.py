"""Put-after placement (30 November 2026): the rule, the upload's refusals, the stored placement and the
game's whole-book read, with stand-ins for PostgreSQL.

put_after_cases.json is an identical copy of the cases the site and the game share
(test_area/put-after-20261130/hints/cases.json: the first eight, and five with hints, 30 November
2026); UMST runs the same file through its own rule. A hint, an object of type advice, is placed as an
exercise is. The graph routes' placement is in test_game_graph.py, and test_put_after_postgres.py
checks all of it against PostgreSQL through the application.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
import zipfile
from contextlib import contextmanager
from inspect import getsource
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import book_ingestion, book_read, knowledge, put_after
from scripts import build_book_reads

from test_book_read import book_rows, game_rows, obj  # the tests folder is on sys.path, as pytest puts it

CASES = json.loads((Path(__file__).with_name("put_after_cases.json")).read_text(encoding="utf-8"))["cases"]

# What ad55112 (release 0.0.20, before put-after placement) builds for test_book_read's fixtures: the version,
# and the SHA-256 of the body and of the stored gzip (test_area/put-after-20261130/site-out/golden-ad55112.txt).
GAME_0020 = ("fd482723aabca410f90aca0517c3914075e76dcd343ab95185068daa47fd2a5f",
             "446a63d1d40188f7a888d49805fa784869b91814ac8b35aef4c38ed71c50f7a2",
             "e3762b3f9f5ec8e5c17258219739dccf69f16dac49a46356d8f5b408256b4fad")
WEB_0020 = ("b463009f542b67d195c83b1604fe037daac66c413ff7f7f3beec089ff318f51c",
            "65ba7dfefc1efa86306dfa0c7c30c42a203ef0748ffb7b9d92b26666e011dbe2",
            "46fffe3cddaa318fbc355f8cdbb0ba3e1cf7aa803b8f24ea2ee6bae7391a2449")


def fingerprint(built):
    return built.version, hashlib.sha256(built.body).hexdigest(), hashlib.sha256(built.body_gzip).hexdigest()


# --- the rule, on the shared cases ----------------------------------------------------------------

def test_the_shared_cases_file_is_the_one_both_sides_keep():
    data = Path(__file__).with_name("put_after_cases.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "2a1555e00d56a34d3db3a31b61dd3227d610b25e250ca559c4aa246030094401"
    assert len(CASES) == 13
    assert sum(any(item["type"] == "advice" for item in case["objects"]) for case in CASES) == 5


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_every_shared_case(case):
    placed = put_after.placement(case["objects"])
    got = [[knowledge_id, section] for knowledge_id, section in placed.order]
    assert got == case["placed"]
    assert sorted(knowledge_id for knowledge_id, _ in got) == sorted(item["id"] for item in case["objects"])
    # given its own answer again, the rule changes nothing
    by_id = {item["id"]: item for item in case["objects"]}
    again = put_after.placement([{**by_id[knowledge_id], "section_id": section} for knowledge_id, section in got])
    assert [[knowledge_id, section] for knowledge_id, section in again.order] == got
    assert again.kept == placed.kept


def test_which_pointers_are_kept_in_the_broken_case():
    case = next(case for case in CASES if case["name"].startswith("broken pointers"))
    # 1 is neither an exercise nor a hint, 2 names a missing object, 3 itself, 4 and 5 a circle; 6 names a member
    # of the circle
    assert put_after.placement(case["objects"]).kept == {6: 4}


def test_which_pointers_are_kept_in_the_hint_cases():
    kept = {case["name"]: put_after.placement(case["objects"]).kept for case in CASES}
    assert kept["a hint follows its exercise, which follows its theorem; the next exercise stays where it is "
                "printed"] == {3: 1, 4: 3}
    assert kept["a hint may name any object; a definition that carries a pointer keeps its place"] == {2: 1}
    # 2 and 3 name each other: a circle of an exercise and its hint; 5 names 2 and is kept
    assert kept["an exercise and its hint that name each other both stay where they are printed; a second hint "
                "that names the exercise is still placed"] == {5: 2}


def test_only_the_types_exercise_and_advice_exactly_are_placed():
    for type_, placed in (("exercise", True), ("advice", True), ("Advice", False), ("hint", False),
                          (" advice", False), ("advice ", False), ("exercise\n", False),
                          ("supporting_exercise", False), ("remark", False), (None, False)):
        objects = [{"id": 1, "type": "theorem", "section_id": 10, "put_after": None},
                   {"id": 2, "type": "definition", "section_id": 10, "put_after": None},
                   {"id": 3, "type": type_, "section_id": 20, "put_after": 1}]
        answer = put_after.placement(objects)
        assert answer.kept == ({3: 1} if placed else {}), type_
        assert answer.order == ([(1, 10), (3, 10), (2, 10)] if placed else [(1, 10), (2, 10), (3, 20)]), type_


def test_a_long_chain_is_placed_without_recursion():
    objects = [{"id": 0, "type": "theorem", "section_id": 1, "put_after": None}]
    objects += [{"id": n, "type": "exercise", "section_id": 2, "put_after": n - 1} for n in range(1, 5001)]
    objects.reverse()  # printed the other way round: the theorem last
    placed = put_after.placement(objects)
    assert [knowledge_id for knowledge_id, _ in placed.order] == list(range(5001))
    assert {section for _, section in placed.order} == {1}
    # 0 an exercise naming 5001, which names 5000: a circle of 5,002, so no pointer is kept
    closed = [item if item["id"] else {"id": 0, "type": "exercise", "section_id": 1, "put_after": 5001}
              for item in objects] + [{"id": 5001, "type": "exercise", "section_id": 2, "put_after": 5000}]
    placed = put_after.placement(closed)
    assert placed.kept == {}
    assert [knowledge_id for knowledge_id, _ in placed.order] == [item["id"] for item in closed]


def test_resolve_turns_source_keys_into_ids_and_names_nothing_for_a_missing_or_shared_key():
    rows = [
        {"id": 1, "type": "theorem", "section_id": 10, "source_key": "a"},
        {"id": 2, "type": "exercise", "section_id": 20, "source_key": "b", "put_after": "a"},
        {"id": 3, "type": "exercise", "section_id": 20, "source_key": "c", "put_after": "gone"},
        {"id": 4, "type": "exercise", "section_id": 20, "source_key": "d", "put_after": "twice"},
        {"id": 5, "type": "lemma", "section_id": 20, "source_key": "twice"},
        {"id": 6, "type": "lemma", "section_id": 30, "source_key": "twice"},
        {"id": 7, "type": "exercise", "section_id": 30, "source_key": None, "put_after": 1},  # not text
    ]
    assert [item["put_after"] for item in put_after.resolve(rows)] == [None, 1, None, None, None, None, None]
    # the game's read gives the pointers apart, by id
    assert [item["put_after"] for item in put_after.resolve(rows, {3: "a"})] == [None, None, 1, None, None, None, None]


# --- the upload's refusals ------------------------------------------------------------------------

def exercise(key, put, *, type_="exercise", section="s2"):
    return {"source_key": key, "section_source_key": section, "type": type_, "statement": key,
            "source_metadata": {"order": [2, 388], "put_after": put}}


UPLOAD = [
    {"source_key": "scope-ab12:7", "type": "theorem", "section_source_key": "scope-ab12", "statement": "T",
     "source_metadata": {"order": [2, 41]}},
    {"source_key": "scope-cd34:15", "type": "exercise", "label": "Exercise 3.12", "section_source_key": "scope-cd34",
     "statement": "E", "source_metadata": {"order": [2, 388], "put_after": "scope-ab12:7"}},
]


def test_the_upload_of_common_md_is_taken():
    assert put_after.check_upload(UPLOAD) == {"scope-cd34:15": "scope-ab12:7"}


def test_an_upload_with_marked_hints_is_taken():
    # a hint after its exercise, a question's part 2 after part 1 with a hint between them, and a hint that
    # names a theorem: the upload does not check what a hint names
    objects = UPLOAD + [exercise("scope-cd34:16", "scope-cd34:15", type_="advice"),
                        exercise("scope-cd34:17", "scope-cd34:15"),
                        exercise("scope-cd34:18", "scope-ab12:7", type_="advice")]
    assert put_after.check_upload(objects) == {"scope-cd34:15": "scope-ab12:7", "scope-cd34:16": "scope-cd34:15",
                                               "scope-cd34:17": "scope-cd34:15", "scope-cd34:18": "scope-ab12:7"}


def test_an_upload_without_the_key_or_with_null_has_no_pointer():
    plain = [{"source_key": "a", "type": "exercise", "source_metadata": {"order": [1]}},
             {"source_key": "b", "type": "exercise", "source_metadata": {"put_after": None}},
             {"source_key": "c", "type": "theorem", "source_metadata": {"put_after": None}},
             {"source_key": "d", "type": "exercise"}, {"source_key": "e", "source_metadata": []}, "not an object"]
    assert put_after.check_upload(plain) == {}


REFUSALS = [
    ("not_text", [exercise("x", "")],
     "Object 'x': source_metadata.put_after must be the source_key of another object of this upload, "
     "a non-empty string"),
    ("not_text", [exercise("x", 7)], None),
    ("not_text", [exercise("x", ["a"])], None),
    ("not_text", [exercise("x", True)], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="theorem")],
     "Object 'x' is of type 'theorem'; only an exercise or a hint (type advice) may carry source_metadata.put_after"),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="supporting_exercise")], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="definition")], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="Advice")],  # types are matched exactly
     "Object 'x' is of type 'Advice'; only an exercise or a hint (type advice) may carry source_metadata.put_after"),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="hint")], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_=" advice")], None),  # nor with a space beside it
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="advice ")], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_="exercise\n")], None),
    ("wrong_type", [UPLOAD[0], exercise("x", "scope-ab12:7", type_=None)],
     "Object 'x' is of type 'just a statement'; only an exercise or a hint (type advice) may carry "
     "source_metadata.put_after"),
    ("not_text", [exercise("x", "", type_="advice")], None),
    ("itself", [exercise("x", "x")], "Object 'x': source_metadata.put_after names the object itself"),
    ("itself", [exercise("x", "x", type_="advice")], None),
    ("unknown_object", [exercise("x", "nowhere", type_="advice")], None),
    ("unknown_object", [exercise("x", "nowhere")],
     "Object 'x': source_metadata.put_after names 'nowhere', which is no object of this upload"),
    ("unknown_object", [UPLOAD[0], exercise("x", "scope-ab12:7 ")], None),  # source keys are matched exactly
    ("ambiguous_object", [exercise("x", "t"), exercise("t", None, type_="theorem", section="s1"),
                          exercise("t", None, type_="lemma", section="s2")],
     "Object 'x': source_metadata.put_after names 't', which 2 objects of this upload hold"),
    ("circle", [exercise("a", "b"), exercise("b", "c"), exercise("c", "a")],
     "Object 'a': following source_metadata.put_after comes back to it: 'a' -> 'b' -> 'c' -> 'a'"),
    ("circle", [UPLOAD[0], exercise("d", "a"), exercise("a", "b"), exercise("b", "a")],
     "Object 'a': following source_metadata.put_after comes back to it: 'a' -> 'b' -> 'a'"),
    # an exercise and its hint that name each other
    ("circle", [UPLOAD[0], exercise("a", "b"), exercise("b", "a", type_="advice")],
     "Object 'a': following source_metadata.put_after comes back to it: 'a' -> 'b' -> 'a'"),
]


@pytest.mark.parametrize(("rule", "objects", "message"), REFUSALS)
def test_each_broken_guarantee_is_refused_naming_the_object_and_the_rule(rule, objects, message):
    with pytest.raises(put_after.Refused) as caught:
        put_after.check_upload(objects)
    assert caught.value.rule == rule
    assert caught.value.source_key in {"x", "a"}
    if message is not None:
        assert caught.value.message == message
    assert caught.value.detail() == {"code": "put_after_invalid", "source_key": caught.value.source_key,
                                     "rule": rule, "message": caught.value.message}


def test_the_first_broken_object_in_the_uploads_order_is_named():
    with pytest.raises(put_after.Refused) as caught:
        put_after.check_upload([exercise("first", "nowhere"), exercise("second", "")])
    assert caught.value.source_key == "first"


def test_a_long_chain_or_circle_in_an_upload_is_checked_in_one_pass():
    # each exercise names the next and the last a theorem: 20,000 pointers, each key walked once
    objects = [{"source_key": "t", "type": "theorem", "source_metadata": {}}]
    objects += [exercise(f"e{n}", f"e{n + 1}" if n < 19999 else "t") for n in range(20000)]
    started = time.perf_counter()
    assert len(put_after.check_upload(objects)) == 20000
    # the last names the first instead: a circle of 20,000, refused at the upload's first object on it
    objects[-1] = exercise("e19999", "e0")
    with pytest.raises(put_after.Refused) as caught:
        put_after.check_upload(objects)
    assert time.perf_counter() - started < 5  # a walk from every object took 8 seconds for a chain of 2,000
    assert (caught.value.rule, caught.value.source_key) == ("circle", "e0")
    # a long circle is named by its first objects and its size, not by all of it
    assert caught.value.message.endswith("-> 'e11' -> ... (20000 objects in all) -> 'e0'")
    assert len(caught.value.message) < 400


def archive(manifest):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest))
    return buffer


def manifest(objects):
    return {"schema_version": 2, "book": {"source_key": "b", "title": "B"},
            "sections": [{"source_key": key, "section_number": key} for key in ("s1", "s2", "scope-ab12", "scope-cd34")],
            "objects": objects, "embeddings": [], "images": []}


def test_the_upload_answers_422_before_it_opens_a_transaction(monkeypatch):
    @contextmanager
    def never():
        raise AssertionError("a refused upload must store nothing")
        yield  # pragma: no cover

    monkeypatch.setattr(book_ingestion, "transaction", never)

    async def seek(at):
        return None

    upload = SimpleNamespace(seek=seek, file=archive(manifest([exercise("x", "x")])))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(book_ingestion.ingest_book_archive(upload))
    assert caught.value.status_code == 422
    assert caught.value.detail == {"code": "put_after_invalid", "source_key": "x", "rule": "itself",
                                   "message": "Object 'x': source_metadata.put_after names the object itself"}


def test_the_key_on_another_type_answers_wrong_type_before_a_transaction_and_a_hint_passes_the_check(monkeypatch):
    @contextmanager
    def never():
        raise AssertionError("a refused upload must store nothing")
        yield  # pragma: no cover

    monkeypatch.setattr(book_ingestion, "transaction", never)

    async def seek(at):
        return None

    upload = SimpleNamespace(seek=seek, file=archive(manifest([UPLOAD[0], exercise("x", "scope-ab12:7",
                                                                                     type_="remark")])))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(book_ingestion.ingest_book_archive(upload))
    assert caught.value.status_code == 422
    assert caught.value.detail == {
        "code": "put_after_invalid", "source_key": "x", "rule": "wrong_type",
        "message": "Object 'x' is of type 'remark'; only an exercise or a hint (type advice) may carry "
                   "source_metadata.put_after"}
    # the same upload with the key on a hint passes the check and reaches the transaction
    upload = SimpleNamespace(seek=seek, file=archive(manifest([UPLOAD[0], exercise("x", "scope-ab12:7",
                                                                                     type_="advice")])))
    with pytest.raises(AssertionError, match="a refused upload must store nothing"):
        asyncio.run(book_ingestion.ingest_book_archive(upload))


def test_the_upload_stores_the_placement_with_its_objects_and_answers_its_count():
    ingest = getsource(book_ingestion.ingest_book_archive)
    assert ingest.index("_validate_manifest(") < ingest.index("put_after.check_upload(") < ingest.index(
        "with transaction()")
    assert ingest.index("_upsert_objects(") < ingest.index("apply_graph_sidecar(") < ingest.index(
        "put_after.refresh(") < ingest.index("book_read.refresh_all(")
    assert '"put_after_count": put_after_count' in ingest
    submit = getsource(knowledge.submit_knowledge)
    assert submit.index("_queue_embeddings(") < submit.index("put_after.refresh(") < submit.index(
        "book_read.refresh_all(")
    one = getsource(build_book_reads._one)
    assert one.index("book_read.lock(") < one.index("put_after.refresh(") < one.index("for read in book_read.READS")


# --- the stored placement --------------------------------------------------------------------------

class Book:
    """Answers put_after.refresh's read with fixed rows and keeps every statement."""

    def __init__(self, rows):
        self.rows = rows
        self.statements: list[tuple[str, object]] = []

    def execute(self, sql, params=None):
        self.statements.append((" ".join(sql.split()), params))

    def fetchall(self):
        assert self.statements[-1][0].startswith("SELECT k.knowledge_id AS id")
        return self.rows

    def ran(self, fragment):
        return [params for sql, params in self.statements if fragment in sql]


def row(knowledge_id, section_id, type_, key, pointer=None):
    return {"id": knowledge_id, "section_id": section_id, "type": type_, "source_key": key, "put_after": pointer}


def test_refresh_fills_every_object_of_a_book_that_holds_a_placement(monkeypatch):
    written = []
    monkeypatch.setattr(put_after, "execute_values",
                        lambda cur, sql, values, template=None, page_size=None: written.append((sql, values, template)))
    cur = Book([row(5, 10, "theorem", "t"), row(6, 10, "definition", "d"), row(7, 30, "exercise", "e", "t"),
                row(8, 30, "exercise", "f", "missing")])
    assert put_after.refresh(cur, 18) == 1
    [(sql, values, template)] = written
    assert "UPDATE knowledge AS k SET placed_order = v.placed_order, placed_section_id = v.placed_section_id" in sql
    assert "IS DISTINCT FROM" in sql and template == "(%s::int, %s::int, %s::int)"
    assert values == [(5, 1, None), (7, 2, 10), (6, 3, None), (8, 4, None)]
    # the book's other objects (inactive ones, say) are cleared
    assert cur.ran("SET placed_order = NULL, placed_section_id = NULL") == [(18, [5, 7, 6, 8])]
    [(read, params)] = [(sql, params) for sql, params in cur.statements if sql.startswith("SELECT")]
    assert params == (18,) and "k.is_active" in read and "lk.language_id = 1" in read
    assert read.endswith("ORDER BY " + " ".join(put_after.PRINTED_ORDER.split()))
    assert "jsonb_typeof(k.source_metadata->'put_after') = 'string'" in read


def test_refresh_stores_a_hints_placement_and_counts_it(monkeypatch):
    written = []
    monkeypatch.setattr(put_after, "execute_values",
                        lambda cur, sql, values, template=None, page_size=None: written.append(values))
    # 7 an exercise read after 5, 8 its hint read after 7, 9 a hint read after 6, which stays where it is printed;
    # 10 a remark whose pointer is not kept
    cur = Book([row(5, 10, "theorem", "t"), row(6, 10, "exercise", "d"), row(7, 30, "exercise", "e", "t"),
                row(8, 30, "advice", "h", "e"), row(9, 30, "advice", "i", "d"), row(10, 30, "remark", "r", "t")])
    assert put_after.refresh(cur, 18) == 3
    [values] = written
    assert values == [(5, 1, None), (7, 2, 10), (8, 3, 10), (6, 4, None), (9, 5, 10), (10, 6, None)]


def test_refresh_of_a_book_without_a_placement_only_clears_what_is_set(monkeypatch):
    monkeypatch.setattr(put_after, "execute_values", lambda *args, **kwargs: pytest.fail("nothing to fill"))
    cur = Book([row(5, 10, "theorem", "t"), row(7, 30, "exercise", "e", "e")])
    assert put_after.refresh(cur, 18) == 0
    [clear] = cur.ran("SET placed_order = NULL")
    assert clear == (18, [])
    sql = next(sql for sql, _ in cur.statements if "SET placed_order = NULL" in sql)
    assert "(k.placed_order IS NOT NULL OR k.placed_section_id IS NOT NULL)" in sql  # a book never placed: no write


def test_the_printed_order_is_the_whole_book_reads():
    assert put_after.PRINTED_ORDER in book_read._OBJECTS


# --- the game's whole-book read --------------------------------------------------------------------

def pointed(pointers, **options):
    """game_rows() with each text carrying the stored pointer of its object, by id."""
    rows = game_rows(**options)
    rows.texts = [{**text, "put_after": pointers.get(text["id"])} for text in rows.texts]
    return rows


def test_a_book_without_a_kept_pointer_gives_the_bytes_and_version_it_gave_before():
    assert fingerprint(book_read.build_game(game_rows(), 18)) == GAME_0020
    assert fingerprint(book_read.build(book_rows(), 18)) == WEB_0020
    # objects in the query's order 3, 1, 2, 4, all theorems: none of these pointers can be kept
    for pointers in ({}, {1: None}, {1: "key-3"}, {2: "key-99"}, {3: "key-3"}):
        assert fingerprint(book_read.build_game(pointed(pointers), 18)) == GAME_0020, pointers
    exercises = pointed({1: "key-2", 2: "key-1"})  # a circle of two exercises
    for item in exercises.objects:
        item["type"] = "exercise"
    plain = game_rows()
    for item in plain.objects:
        item["type"] = "exercise"
    assert book_read.build_game(exercises, 18).body == book_read.build_game(plain, 18).body


def placed_rows():
    """game_rows() with 2 an exercise of section 1802 read after 3, and 4 an exercise read after 2."""
    rows = pointed({2: "key-3", 4: "key-2"})
    rows.objects = [obj(3, 70), obj(1, 71), obj(2, 70, section_id=1802, type="exercise"),
                    obj(4, 72, role=None, type="exercise")]
    return rows


def test_the_game_reads_a_placed_book_in_placed_order_with_put_after_and_the_printed_section():
    game = book_read.build_game(placed_rows(), 18).answer
    assert [item["id"] for item in game["objects"]] == [3, 2, 4, 1]
    by_id = {item["id"]: item for item in game["objects"]}
    assert (by_id[2]["put_after"], by_id[4]["put_after"]) == (3, 2)
    assert "put_after" not in by_id[3] and "put_after" not in by_id[1]
    assert by_id[2]["section_id"] == 1802 and by_id[4]["section_id"] == 1801  # as printed
    assert game["crystals"] == [{"id": 70, "members": [3, 2]}]
    # everything else as the same book without the pointers gives it
    unplaced = placed_rows()
    unplaced.texts = [{key: value for key, value in text.items() if key != "put_after"} for text in unplaced.texts]
    plain = book_read.build_game(unplaced, 18).answer
    assert [item["id"] for item in plain["objects"]] == [3, 1, 2, 4]
    assert {item["id"]: {k: v for k, v in item.items() if k != "put_after"} for item in game["objects"]} == {
        item["id"]: item for item in plain["objects"]}
    for key in ("sections", "relations", "counts", "pages", "format", "grimoire_id", "graph_capability"):
        assert game[key] == plain[key], key


def test_the_game_reads_a_placed_hint_in_placed_order_with_put_after_and_the_printed_section():
    rows = placed_rows()  # 4 a hint (type advice) read after the exercise 2, which is read after 3
    rows.objects[3]["type"] = "advice"
    game = book_read.build_game(rows, 18).answer
    assert [item["id"] for item in game["objects"]] == [3, 2, 4, 1]
    by_id = {item["id"]: item for item in game["objects"]}
    assert (by_id[2]["put_after"], by_id[4]["put_after"]) == (3, 2)
    assert by_id[4]["type"] == "advice" and by_id[4]["section_id"] == 1801  # as printed
    # a hint that names an object which stays where it is printed
    rows = pointed({2: "key-4"})
    rows.objects = [obj(3, 70), obj(1, 71), obj(2, 70, section_id=1802, type="advice"), obj(4, 72, role=None)]
    game = book_read.build_game(rows, 18).answer
    assert [item["id"] for item in game["objects"]] == [3, 1, 4, 2]
    assert next(item for item in game["objects"] if item["id"] == 2)["put_after"] == 4


def test_a_book_whose_hints_hold_only_pointers_that_cannot_be_kept_gives_the_bytes_it_gave_before():
    def typed(rows):
        for item in rows.objects:
            item["type"] = "advice"
        return rows

    plain = book_read.build_game(typed(game_rows()), 18).body
    # a circle of two hints, a hint naming itself, a hint naming no object of the book
    for pointers in ({1: "key-2", 2: "key-1"}, {3: "key-3"}, {4: "key-99"}):
        assert book_read.build_game(typed(pointed(pointers)), 18).body == plain, pointers


def test_a_placed_crystal_lists_its_members_in_placed_order():
    rows = pointed({2: "key-1"})
    rows.objects = [obj(3, 70), obj(1, 71), obj(2, 70, type="exercise"), obj(4, 72)]
    rows.objects[1]["crystal_id"] = 70
    game = book_read.build_game(rows, 18).answer
    assert [item["id"] for item in game["objects"]] == [3, 1, 2, 4]  # 2 already follows 1
    assert game["crystals"] == [{"id": 70, "members": [3, 1, 2]}]
    rows = pointed({3: "key-4"})
    rows.objects = [obj(3, 70, type="exercise"), obj(1, 71), obj(2, 70), obj(4, 72)]
    game = book_read.build_game(rows, 18).answer
    assert [item["id"] for item in game["objects"]] == [1, 2, 4, 3]
    assert game["crystals"] == [{"id": 70, "members": [2, 3]}]


def test_the_game_read_is_the_rule_applied_to_the_printed_list_and_stable_on_its_own_answer():
    game = book_read.build_game(placed_rows(), 18).answer
    rows = [{"id": item["id"], "type": item["type"], "section_id": item["section_id"],
             "put_after": item.get("put_after")} for item in game["objects"]]
    assert [knowledge_id for knowledge_id, _ in put_after.placement(rows).order] == [3, 2, 4, 1]


def test_the_web_demos_read_ignores_the_pointers():
    rows = placed_rows()
    web = book_read.build(rows, 18)
    assert [item["id"] for item in web.answer["objects"]] == [3, 1, 2, 4]
    assert all("put_after" not in item for item in web.answer["objects"])
    assert not [sql for sql, _ in rows.statements if "put_after" in sql]  # it never reads them
    assert "put_after" not in book_read._OBJECTS


def test_a_pointer_that_cannot_be_kept_is_left_out_and_the_read_never_fails():
    rows = placed_rows()
    rows.texts = [{**text, "put_after": {2: "key-99", 4: "key-2"}.get(text["id"])} for text in rows.texts]
    game = book_read.build_game(rows, 18).answer  # 2's object has gone, so 2 stays where it is printed
    assert [item["id"] for item in game["objects"]] == [3, 1, 2, 4]
    assert "put_after" not in {key for item in game["objects"] if item["id"] == 2 for key in item}
    assert next(item for item in game["objects"] if item["id"] == 4)["put_after"] == 2


def test_the_game_reads_each_pointer_with_its_texts_in_one_query():
    rows = placed_rows()
    book_read.build_game(rows, 18)
    assert len(rows.statements) == 7  # as before: no query of its own
    texts = rows.statements[4][0]
    assert "lk.statement" in texts and " ".join(put_after.POINTER_SQL.split()) + " AS put_after" in texts
