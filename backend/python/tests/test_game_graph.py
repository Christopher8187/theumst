"""The game's graph routes (0.0.19) and their reads, over an in-memory graph; no database.

FakeGraph answers each GraphSource method from a small graph of three books, one of them hidden, as
SqlGraph answers it from PostgreSQL: active objects of visible books only. The service's logic (the
support component, detached proofs, the walk over crystals, the word budget, sections and book order)
runs on it unchanged. The SQL itself is checked for its visibility filter on a recording cursor; the
checks on theumst.com run each route once against the 28 books. Since 0.0.20 the object route names
its object's figures; test_book_read_postgres.py checks them against the game's book and its figure
batches in PostgreSQL.
"""
from __future__ import annotations

import itertools
import json
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import game
from app.routers import game_graph as graph_router
from app.services import book_read, game_graph, put_after
from app.services.game_graph import SqlGraph

R, M, HIDDEN = 18, 25, 40


class FakeGraph:
    """Books, sections, objects, crystals and arrows held in dictionaries."""

    def __init__(self):
        self.books: dict[int, dict] = {}
        self.sections_by_id: dict[int, dict] = {}
        self.objects_by_id: dict[int, dict] = {}
        self.edges: list[tuple[int, str, int, int]] = []
        self.scans: dict[int, tuple[list, object]] = {}
        self.figure_rows: dict[int, list[dict]] = {}
        self.calls: list[str] = []

    # building
    def book(self, grimoire_id, title, visible=True):
        self.books[grimoire_id] = {"title": title, "visible": visible}

    def sec(self, section_id, book, number, name, parent=None):
        self.sections_by_id[section_id] = {"section_id": section_id, "grimoire_id": book, "parent_section": parent,
                                           "section_number": number, "section_name": name}

    def obj(self, knowledge_id, book, section, type_, crystal, *, name="", label="", statement="s",
            working="", order=None, key=None, default=False, active=True):
        self.objects_by_id[knowledge_id] = {
            "knowledge_id": knowledge_id, "grimoire_id": book, "section_id": section, "type": type_,
            "crystal_id": crystal, "name": name, "label": label, "statement": statement, "working": working,
            "working_summary": "", "order": knowledge_id if order is None else order,
            "source_key": key or f"k{knowledge_id}", "default": default, "active": active,
            # knowledge.placed_order and placed_section_id (migration 019), as put_after.refresh stores them
            "placed_order": None, "placed_section": None,
        }

    def place(self, grimoire_id, placement):
        """Store a book's put-after placement as put_after.refresh does: placement.order for every object."""
        for place, (knowledge_id, section) in enumerate(placement.order, 1):
            row = self.objects_by_id[knowledge_id]
            row["placed_order"] = place
            row["placed_section"] = section if knowledge_id in placement.kept else None

    def _section_of(self, knowledge_id):
        """The section the reader meets the object in: SqlGraph's COALESCE(placed_section_id, section_id)."""
        row = self.objects_by_id[knowledge_id]
        return row["section_id"] if row["placed_section"] is None else row["placed_section"]

    def _place_key(self, knowledge_id):
        """SqlGraph's _ORDER: placed_order NULLS LAST, then the printed order, then the id."""
        row = self.objects_by_id[knowledge_id]
        return (row["placed_order"] is None, row["placed_order"] or 0, row["order"], knowledge_id)

    def uses(self, user, *used):
        for item in used:
            self.edges.append((self.objects_by_id[user]["grimoire_id"], "dependency", item, user))

    def supports(self, supporter, supported):
        self.edges.append((self.objects_by_id[supporter]["grimoire_id"], "supports", supporter, supported))

    def figure(self, knowledge_id, source_image_id, caption, storage_key, *, page=None,
               at=datetime(2026, 11, 20, 9, 30, tzinfo=timezone.utc)):
        """A figure of the object, as SqlGraph.figures reads it: only active ones, stored under a shown book."""
        self.figure_rows.setdefault(knowledge_id, []).append({
            "source_image_id": source_image_id, "semantic_context_name": caption, "storage_key": storage_key,
            "url": f"https://bucket.invalid/{source_image_id}", "metadata": {} if page is None else {"page": page},
            "updated_at": at,
        })

    # reading
    def _visible(self, knowledge_id):
        row = self.objects_by_id.get(knowledge_id)
        return row is not None and row["active"] and self.books[row["grimoire_id"]]["visible"]

    def _row(self, knowledge_id, working=False):
        row = self.objects_by_id[knowledge_id]
        size = sum(1 for other in self.objects_by_id
                   if self._visible(other) and self.objects_by_id[other]["crystal_id"] == row["crystal_id"])
        out = {key: row[key] for key in ("knowledge_id", "source_key", "grimoire_id", "label", "name",
                                         "statement", "type", "crystal_id")}
        out.update(book_title=self.books[row["grimoire_id"]]["title"], crystal_size=size,
                   section_id=self._section_of(knowledge_id))
        if working:
            out.update(working=row["working"], working_summary=row["working_summary"])
        return out

    def _book_order(self, grimoire_id):
        ids = [i for i, row in self.objects_by_id.items() if row["grimoire_id"] == grimoire_id and self._visible(i)]
        return sorted(ids, key=self._place_key)

    def find(self, *, knowledge_id=None, source_key=None, grimoire_id=None):
        self.calls.append("find")
        hits = [i for i, row in self.objects_by_id.items() if self._visible(i) and (
            i == knowledge_id if knowledge_id is not None else
            row["source_key"] == source_key and (grimoire_id is None or row["grimoire_id"] == grimoire_id))]
        return [self._row(i) for i in sorted(hits, key=lambda i: (self.objects_by_id[i]["grimoire_id"], i))][:2]

    def objects(self, ids, *, working=False):
        self.calls.append("objects")
        return {i: self._row(i, working) for i in ids if self._visible(i)}

    def arrows(self, ends, relation, side):
        self.calls.append(f"arrows:{relation}:{side}")
        out = []
        for book, end in ends:
            for edge_book, kind, source, target in self.edges:
                if edge_book != book or kind != relation:
                    continue
                here, other = (target, source) if side == "in" else (source, target)
                if here == end and self._visible(other):
                    row = self.objects_by_id[other]
                    out.append({"end": end, "other": other, "other_type": row["type"],
                                "other_crystal_id": row["crystal_id"], "grimoire_id": book})
        return sorted(out, key=lambda row: (row["end"], row["other"]))

    def positions(self, grimoire_id, ids):
        self.calls.append("positions")
        order = self._book_order(grimoire_id)
        return {i: order.index(i) + 1 for i in ids if i in order}, len(order)

    def window(self, grimoire_id, first, last):
        return self._book_order(grimoire_id)[first - 1:last]

    def section_objects(self, grimoire_id, section_id, limit):
        order = self._book_order(grimoire_id)
        return [(i, n) for n, i in enumerate(order, 1) if self._section_of(i) == section_id][:limit]

    def sections(self, grimoire_id):
        return [dict(row) for row in self.sections_by_id.values() if row["grimoire_id"] == grimoire_id]

    def section(self, section_id):
        row = self.sections_by_id.get(section_id)
        if row is None or not self.books[row["grimoire_id"]]["visible"]:
            return None
        return {"section_id": section_id, "grimoire_id": row["grimoire_id"],
                "book_title": self.books[row["grimoire_id"]]["title"]}

    def _members_of(self, crystal_id, books=None):
        ids = [i for i, row in self.objects_by_id.items() if row["crystal_id"] == crystal_id and self._visible(i)
               and (books is None or row["grimoire_id"] in books)]
        ids.sort(key=lambda i: (self.objects_by_id[i]["grimoire_id"], self._place_key(i)))
        return [{"crystal_id": crystal_id, "knowledge_id": i, "grimoire_id": self.objects_by_id[i]["grimoire_id"],
                 "type": self.objects_by_id[i]["type"], "default": self.objects_by_id[i]["default"]} for i in ids]

    def _read(self, rows):
        """Counts the member rows a query would hand back: what C56 is about."""
        self.member_rows = getattr(self, "member_rows", 0) + len(rows)
        return rows

    def members(self, crystal_ids):
        self.calls.append("members")
        return self._read([row for crystal_id in crystal_ids for row in self._members_of(crystal_id)])

    def book_members(self, crystal_ids, books):
        self.calls.append("book_members")
        return self._read([row for crystal_id in crystal_ids for row in self._members_of(crystal_id, set(books))])

    def first_members(self, crystal_ids):
        self.calls.append("first_members")
        rows = []
        for crystal_id in crystal_ids:
            every = self._members_of(crystal_id)
            rows += [row for row in every if row["type"] != "reference"][:1]
            rows += [row for row in every if row["type"] == "reference"][:1]
        return self._read(rows)

    def members_page(self, crystal_id, reader_grimoire_id, offset, limit):
        self.calls.append("members_page")
        rows = sorted(self._members_of(crystal_id),
                      key=lambda row: (not row["default"], row["grimoire_id"] != reader_grimoire_id))
        return self._read(rows[offset:offset + limit])

    def member_count(self, crystal_id):
        self.calls.append("member_count")
        return len(self._members_of(crystal_id))

    def pages(self, knowledge_id):
        return self.scans.get(knowledge_id, ([], None))

    def figures(self, knowledge_id):
        self.calls.append(f"figures:{knowledge_id}")
        rows = [dict(row) for row in self.figure_rows.get(knowledge_id, [])] if self._visible(knowledge_id) else []
        self.figure_rows_read = getattr(self, "figure_rows_read", 0) + len(rows)  # as member_rows, for C56
        return rows

    def match(self, source_keys):
        return [{"source_key": row["source_key"], "knowledge_id": i, "grimoire_id": row["grimoire_id"]}
                for i, row in sorted(self.objects_by_id.items())
                if row["source_key"] in source_keys and self._visible(i)]


def graph() -> FakeGraph:
    """Book 18 (the reader's), book 25 (another), book 40 (hidden).

    Book 18, in book order: 10 a definition; 11 a definition; 12 a supporting lemma supporting 13; 13 a
    theorem using 11 and 12; 14 a supporting exercise supporting 12 and using 11; fifteen remarks; 40 a
    reference; 31 a detached proof in another chapter using 10, 12 and 13, so proving 13.
    Book 25: 52 (crystal 9052, only here) uses 53 and 55; 53 uses 51; 51 is in 11's crystal; 55 is in
    40's crystal, which book 18 holds only as a reference; 50 shares 13's crystal.
    """
    g = FakeGraph()
    g.book(R, "Topological Spaces")
    g.book(M, "Topology (Munkres)")
    g.book(HIDDEN, "Hidden", visible=False)
    g.sec(100, R, "1", "Spaces")
    g.sec(101, R, "1", "Open sets", parent=100)
    g.sec(110, R, "2", "Connectedness")
    g.sec(111, R, "1", "Connected spaces", parent=110)
    g.sec(120, R, "3", "Proofs")
    g.sec(121, R, "1", "Detached proofs", parent=120)
    g.sec(200, M, "23", "Connected spaces")
    g.sec(400, HIDDEN, "1", "Hidden")
    g.obj(10, R, 101, "definition", 9010, name="Topology", label="Definition 1.1", statement="A topology is a family")
    g.obj(11, R, 111, "definition", 9011, name="Connected", label="Definition 2.1", statement="A space is connected")
    g.obj(12, R, 111, "supporting_lemma", 9012, name="Clopen lemma", statement="A clopen set", working="w12")
    g.obj(13, R, 111, "theorem", 9013, name="Images are connected", label="Proposition",
          statement="The image of a connected space is connected", working="*Proof.* w13")
    g.obj(14, R, 111, "supporting_exercise", 9014, name="Two point space", statement="Show it", working="w14")
    for n in range(15, 30):
        g.obj(n, R, 111, "remark", 9000 + n, statement="filler")
    g.obj(40, R, 111, "reference", 9054, name="Separation axiom", statement="See elsewhere", order=30)
    g.obj(31, R, 121, "detachedproof", 9031, name="Second proof", statement="Proves the proposition",
          working="w31", order=31)
    g.supports(12, 13)
    g.supports(14, 12)
    g.uses(13, 11, 12)
    g.uses(12, 10)
    g.uses(14, 11)
    g.uses(31, 10, 12, 13)
    g.uses(11, 10)
    g.obj(50, M, 200, "theorem", 9013, name="Theorem 23.5", statement="Continuous images", default=True, order=1)
    g.obj(51, M, 200, "definition", 9011, name="Connected", statement="No separation", order=2)
    g.obj(53, M, 200, "definition", 9053, name="Separation", statement="A pair of open sets", order=3)
    g.obj(55, M, 200, "definition", 9054, name="Hausdorff", statement="Points separate", order=4)
    g.obj(52, M, 200, "theorem", 9052, name="Lemma 23.2", statement="A connected subspace lies in one side",
          order=5)
    g.uses(52, 53, 55)
    g.uses(53, 51)
    g.uses(50, 51, 52)
    g.obj(60, HIDDEN, 400, "theorem", 9013, name="Hidden copy")
    return g


# --- the service ----------------------------------------------------------------------------

def test_load_gives_the_support_component_detached_proof_and_dependencies():
    g = graph()
    answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=13))
    assert answer["object"]["knowledge_id"] == 13
    assert answer["object"]["working"] == "*Proof.* w13"
    assert (answer["object"]["position"], answer["object"]["book_count"]) == (4, 22)
    members = {m["knowledge_id"]: m for m in answer["component"]}
    assert [m["knowledge_id"] for m in answer["component"]] == [12, 31, 14]
    assert (members[12]["why"], members[12]["of"]) == ("supports", 13)
    assert (members[31]["why"], members[31]["of"]) == ("proof_of", 13)
    assert (members[14]["why"], members[14]["of"]) == ("supports", 12)
    assert members[12]["working"] == "w12" and members[31]["working"] == "w31"
    assert members[12]["far"] is False
    assert members[31]["far"] is True
    assert members[31]["away"] == {"objects": 18, "direction": "later", "chapter": "3, Proofs"}
    assert answer["component_truncated"] is False
    deps = [(d["knowledge_id"], d["used_by"]) for d in answer["dependencies"]]
    assert deps == [(10, [12, 31]), (11, [13, 14])]
    assert "working" not in answer["dependencies"][0]


def test_load_from_a_detached_proof_finds_what_it_proves():
    g = graph()
    answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=31))
    first = answer["component"][0]
    assert (first["knowledge_id"], first["why"], first["of"]) == (13, "proved_by", 31)
    assert {m["knowledge_id"] for m in answer["component"]} == {13, 12, 14}


def test_load_of_a_lone_object_has_an_empty_component():
    g = graph()
    answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=10))
    assert answer["component"] == [] and answer["dependencies"] == []


def test_the_component_stops_at_its_limit():
    g = graph()
    for n in range(300, 340):
        g.obj(n, R, 111, "supporting_lemma", 9300 + n, order=100 + n)
        g.supports(n, 13)
    answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=13))
    assert len(answer["component"]) == game_graph.COMPONENT_MEMBERS - 1
    assert answer["component_truncated"] is True


# --- the object's figures (0.0.20) ----------------------------------------------------------

# The object's fields in 0.0.19's answer: one object, its workings and its place in its book.
OBJECT_0019 = {*game_graph.OBJECT_KEYS, "working", "working_summary", "position", "book_count"}
LOAD_0019 = {"object", "component", "component_truncated", "dependencies", "dependencies_truncated"}


def test_load_names_the_objects_figures_as_the_games_book_does():
    g = graph()
    g.figure(13, "fig-2", "The image of a path", "books/18/figures/fig 2.png", page=7,
             at=datetime(2026, 11, 20, 9, 30, 15, 123456, tzinfo=timezone.utc))
    g.figure(13, "fig-9", None, "books/18/figures/fig-9.png", page="vii", at=datetime(2026, 11, 21, 8, 0))
    g.figure(12, "fig-4", "A clopen set", "books/18/figures/fig-4.png")
    answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=13))
    # Each as the game's whole-book read gives it: the governed storage url, the page when a number, UTC to
    # the second (a naive time is UTC), in the order SqlGraph reads them.
    assert answer["object"]["figures"] == [
        {"image": "fig-2", "url": "/api/v1/storage/books/18/figures/fig%202.png", "caption": "The image of a path",
         "page": 7, "updated_at": "2026-11-20T09:30:15Z"},
        {"image": "fig-9", "url": "/api/v1/storage/books/18/figures/fig-9.png", "caption": None, "page": None,
         "updated_at": "2026-11-21T08:00:00Z"},
    ]
    assert set(answer["object"]) == OBJECT_0019 | {"figures"} and set(answer) == LOAD_0019
    # Only the object asked about: a member of its component and its dependencies keep 0.0.19's fields.
    assert [member["knowledge_id"] for member in answer["component"]] == [12, 31, 14]
    assert all("figures" not in row for row in answer["component"] + answer["dependencies"])
    # One read, for the one object, whatever its load holds.
    assert [call for call in g.calls if call.startswith("figures")] == ["figures:13"]


def test_an_object_without_figures_answers_as_before_with_an_empty_list():
    g = graph()
    for knowledge_id in (10, 11, 12, 13, 14, 31, 40, 50, 51, 52, 53, 55):
        answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=knowledge_id))
        assert set(answer) == LOAD_0019
        assert set(answer["object"]) == OBJECT_0019 | {"figures"}, knowledge_id
        assert answer["object"]["figures"] == []
        assert all("figures" not in row for row in answer["component"] + answer["dependencies"])


def test_each_figures_url_names_its_storage_key_as_the_figures_route_reads_it():
    # POST /api/game/grimoires/{id}/figures takes a url naming /api/v1/storage/<key>, percent-encoded as the
    # game's book writes it (game._figure_key); test_book_read_postgres.py sends these urls to it.
    g = graph()
    keys = ["books/18/figures/fig 2.png", "books/18/figures/Größe (a)+b.png", "books/18/figures/50%?#.png"]
    for n, key in enumerate(keys):
        g.figure(13, f"fig-{n}", f"Figure {n}", key)
    figures = game_graph.load(g, game_graph.resolve(g, knowledge_id=13))["object"]["figures"]
    assert [figure["url"] for figure in figures] == [
        "/api/v1/storage/books/18/figures/fig%202.png",
        "/api/v1/storage/books/18/figures/Gr%C3%B6%C3%9Fe%20%28a%29%2Bb.png",
        "/api/v1/storage/books/18/figures/50%25%3F%23.png",
    ]
    assert [game._figure_key(figure["url"]) for figure in figures] == keys


def test_resolve_by_source_key_refuses_hidden_and_ambiguous():
    g = graph()
    with pytest.raises(game_graph.NotFound):
        game_graph.resolve(g, knowledge_id=60)
    assert game_graph.resolve(g, source_key="k50")["knowledge_id"] == 50
    g.objects_by_id[51]["source_key"] = "k11"
    with pytest.raises(game_graph.Ambiguous):
        game_graph.resolve(g, source_key="k11")
    assert game_graph.resolve(g, source_key="k11", grimoire_id=M)["knowledge_id"] == 51


def test_crystal_lists_every_visible_book_preferred_first():
    g = graph()
    answer = game_graph.crystal(g, 9013)
    assert [(m["knowledge_id"], m["default"]) for m in answer["members"]] == [(50, True), (13, False)]
    assert answer["crystal_size"] == 2 and answer["truncated"] is False
    assert all(m["crystal_size"] == 2 for m in answer["members"])
    with pytest.raises(game_graph.NotFound):
        game_graph.crystal(g, 999)


def test_uses_and_used_by_in_book_order_with_crystals():
    g = graph()
    obj = game_graph.resolve(g, knowledge_id=12)
    uses = game_graph.arrows(g, obj, "uses")
    assert [r["knowledge_id"] for r in uses["results"]] == [10]
    used_by = game_graph.arrows(g, obj, "used_by")
    assert [r["knowledge_id"] for r in used_by["results"]] == [13, 31]
    assert used_by["results"][0]["crystal_id"] == 9013 and used_by["results"][0]["crystal_size"] == 2
    assert used_by["count"] == 2


def test_closure_walks_crystals_across_books_and_stops_at_references():
    g = graph()
    answer = game_graph.closure(g, game_graph.resolve(g, knowledge_id=52), reader_grimoire_id=R)
    by_crystal = {c["crystal_id"]: c for c in answer["crystals"]}
    assert [c["crystal_id"] for c in answer["crystals"]] == [9052, 9053, 9054, 9011, 9010]
    assert [c["depth"] for c in answer["crystals"]] == [0, 1, 1, 2, 3]
    start = by_crystal[9052]
    assert start["followed"] == [52] and start["next"] == [9053, 9054] and start["reader_members"] == []
    reference = by_crystal[9054]
    assert reference["walked"] is False and reference["reader_reference"] is True
    assert reference["reader_members"] == [40] and reference["shown"]["knowledge_id"] == 40
    connected = by_crystal[9011]
    assert connected["followed"] == [11] and connected["shown"]["knowledge_id"] == 11
    assert connected["reader_members"] == [11] and connected["transfers"] == 0
    assert by_crystal[9010]["transfers"] == 1
    assert answer["counted"] == [] and answer["gave_up"] is None
    assert answer["reader_grimoire_id"] == R and answer["start_crystal_id"] == 9052


def test_closure_up_follows_what_uses_it():
    g = graph()
    answer = game_graph.closure(g, game_graph.resolve(g, knowledge_id=10), direction="up")
    crystals = [c["crystal_id"] for c in answer["crystals"]]
    assert crystals[0] == 9010
    assert set(crystals) == {9010, 9011, 9012, 9013, 9014, 9031}


def test_closure_counts_past_the_budget_and_gives_up_past_ten_times():
    g = graph()
    obj = game_graph.resolve(g, knowledge_id=52)
    answer = game_graph.closure(g, obj, reader_grimoire_id=R, budget=10)
    assert [c["crystal_id"] for c in answer["crystals"]] == [9052]
    assert answer["words"]["shown"] == game_graph.words("Lemma 23.2") + game_graph.words(
        "A connected subspace lies in one side")
    assert sum(c["crystals"] for c in answer["counted"]) == 4
    # 9 words at depth 0 stay inside ten times a budget of 1; depth 1 passes it, so its crystals are not walked
    small = game_graph.closure(g, obj, reader_grimoire_id=R, budget=1)
    assert small["gave_up"]["depth"] == 1 and "10 words" in small["gave_up"]["reason"]
    assert small["crystals"][0]["walked"] is True
    assert small["counted"] == [{"depth": 1, "crystals": 2, "words": 6 + 4}]
    assert small["words"]["walked"] == 9 + 6 + 4


def test_words_count_a_formula_as_one():
    assert game_graph.words("If $f:X\\to Y$ is continuous") == 4


def test_section_in_book_order_with_its_place():
    g = graph()
    answer = game_graph.section(g, 111)
    assert [s["section_id"] for s in answer["path"]] == [110, 111]
    assert answer["previous"]["section_id"] == 110 and answer["next"]["section_id"] == 120
    assert answer["objects"][0]["knowledge_id"] == 11 and answer["objects"][0]["position"] == 2
    assert answer["section"]["book_title"] == "Topological Spaces"
    assert game_graph.section(g, 110)["children"] == [{"section_id": 111, "number": "1", "name": "Connected spaces"}]
    with pytest.raises(game_graph.NotFound):
        game_graph.section(g, 400)


def test_around_crosses_sections():
    g = graph()
    answer = game_graph.around(g, game_graph.resolve(g, knowledge_id=11), 2, 2)
    assert [o["knowledge_id"] for o in answer["before"]] == [10]
    assert [(o["knowledge_id"], o["position"]) for o in answer["after"]] == [(12, 3), (13, 4)]
    assert answer["object"]["position"] == 2 and answer["book_count"] == 22


def test_pages_give_storage_urls_and_page_numbers():
    g = graph()
    g.scans[13] = ([{"source_image_id": "p2", "storage_key": "books/18/pages/p 2.png", "url": "x",
                     "metadata": {"page": 2, "printed_page": "ii"}},
                    {"source_image_id": "p3", "storage_key": None, "url": "/old", "metadata": None}], [2, 3, "x"])
    answer = game_graph.pages(g, game_graph.resolve(g, knowledge_id=13))
    assert answer["pages"][0] == {"image": "p2", "url": "/api/v1/storage/books/18/pages/p%202.png",
                                  "page": 2, "printed_page": "ii"}
    assert answer["pages"][1] == {"image": "p3", "url": "/old", "page": None, "printed_page": None}
    assert answer["source_pages"] == [2, 3]


def test_match_names_one_object_or_none():
    g = graph()
    g.objects_by_id[51]["source_key"] = "k11"
    answer = game_graph.match(g, [{"source_key": "k13"}, {"source_key": "k11"},
                                  {"source_key": "k11", "grimoire_id": M}, {"source_key": "k60"},
                                  {"source_key": "nothing"}])
    assert [item["knowledge_id"] for item in answer["objects"]] == [13, None, 51, None, None]


# --- the SQL ---------------------------------------------------------------------------------

class RecordingCursor:
    def __init__(self, rows=None):
        self.statements = []
        self.rows = rows or []

    def execute(self, sql, params=None):
        self.statements.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.rows


DEMO = "source_metadata->>'demo' = 'true'"


@pytest.mark.parametrize("call", [
    lambda s: s.find(knowledge_id=1),
    lambda s: s.find(source_key="k", grimoire_id=2),
    lambda s: s.objects([1], working=True),
    lambda s: s.arrows([(18, 1)], "dependency", "in"),
    lambda s: s.arrows([(18, 1)], "supports", "out"),
    lambda s: s.positions(18, [1]),
    lambda s: s.window(18, 1, 5),
    lambda s: s.section_objects(18, 3, 10),
    lambda s: s.sections(18),
    lambda s: s.section(3),
    lambda s: s.book_members([9], [18]),
    lambda s: s.first_members([9]),
    lambda s: s.members_page(9, 18, 0, 500),
    lambda s: s.member_count(9),
    lambda s: s.pages(1),
    lambda s: s.match(["k"]),
    lambda s: s.figures(1),
])
def test_every_query_keeps_to_visible_books(call):
    cur = RecordingCursor()
    call(SqlGraph(cur))
    assert cur.statements and DEMO in cur.statements[0][0]


def test_the_figures_are_one_query_by_the_objects_own_links():
    cur = RecordingCursor([{"source_image_id": "fig-2", "storage_key": "books/18/figures/fig-2.png"}])
    rows = SqlGraph(cur).figures(13)
    assert rows == [{"source_image_id": "fig-2", "storage_key": "books/18/figures/fig-2.png"}]
    [(sql, params)] = cur.statements
    assert params == (13, 13, 13)
    # The game's book's links (book_read._FIGURES) for this one object: a figure link, or the one an upload
    # before migration 012 kept in book_image.knowledge_id; never a page scan.
    assert "SELECT b.book_image_id FROM book_image b WHERE b.knowledge_id = %s" in sql
    assert "l.link_type = 'figure' AND l.knowledge_id = %s" in sql and "'page'" not in sql
    # What the figure batches serve (book_read._FIGURE_KEYS): an active image with a storage key, stored under
    # a shown book, of an active object of a shown book.
    assert "bi.is_active" in sql and "bi.storage_key <> ''" in sql and "k.knowledge_id = %s AND k.is_active" in sql
    assert sql.count(DEMO) == 2
    assert sql.endswith("ORDER BY bi.book_image_id")


def test_queries_bind_their_values():
    cur = RecordingCursor()
    source = SqlGraph(cur)
    source.arrows([(18, 1), (18, 2)], "dependency", "out")
    sql, params = cur.statements[0]
    assert "e.source_knowledge_id = t.knowledge_id" in sql and "e.target_knowledge_id AS other" in sql
    assert params == ([18, 18], [1, 2], "dependency")
    source.find(source_key="scope-1:2", grimoire_id=25)
    sql, params = cur.statements[1]
    assert "k.source_key = %s AND s.grimoire_id = %s" in sql and params == ("scope-1:2", 25)
    assert source.objects([]) == {} and source.arrows([], "dependency", "in") == []
    assert source.book_members([], [18]) == [] and source.book_members([9], []) == [] and source.first_members([]) == []
    assert len(cur.statements) == 2


def test_positions_read_the_count():
    cur = RecordingCursor([{"knowledge_id": 5, "position": 7, "total": 90}])
    assert SqlGraph(cur).positions(18, [5]) == ({5: 7}, 90)


# --- the routes -------------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    g = graph()
    keys = []

    def key(request, *, kind, access_point=None, cost=1):
        keys.append((kind, access_point, cost))
        if request.headers.get("x-api-key") == "no-demo":
            raise game.GameError(403, "demo_access_required", "This account has no Web Demo access")
        return {"api_key_id": 1, "user_id": 7}

    @contextmanager
    def transaction():
        yield None, None

    monkeypatch.setattr(graph_router, "_key", key)
    monkeypatch.setattr(graph_router, "transaction", transaction)
    monkeypatch.setattr(graph_router, "SqlGraph", lambda cur: g)
    app = FastAPI()
    app.include_router(graph_router.router)
    game.install_error_handlers(app)
    test_client = TestClient(app)
    test_client.keys = keys
    test_client.graph = g
    return test_client


HEADERS = {"X-API-Key": "umst_read_test-key", "X-Install-Id": "k7m2qx"}


@pytest.mark.parametrize("path", [
    "/api/game/graph/object?knowledge_id=13",
    "/api/game/graph/object?source_key=k13",
    "/api/game/graph/crystal?knowledge_id=13",
    "/api/game/graph/crystal?crystal_id=9013",
    "/api/game/graph/uses?knowledge_id=13",
    "/api/game/graph/used-by?knowledge_id=13",
    "/api/game/graph/closure?knowledge_id=52&reader_grimoire_id=18&direction=down&words=3000",
    "/api/game/graph/closure?knowledge_id=10&direction=up",
    "/api/game/graph/section?section_id=111",
    "/api/game/graph/section?knowledge_id=13",
    "/api/game/graph/around?knowledge_id=13&before=2&after=2",
    "/api/game/graph/pages?knowledge_id=13",
])
def test_each_route_answers_once(client, path):
    response = client.get(path, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert client.keys == [("graph", "demo", 1)]


def test_the_object_route_gives_its_figures_and_counts_once(client):
    client.graph.figure(13, "fig-2", "The image of a path", "books/18/figures/fig 2.png", page=7)
    response = client.get("/api/game/graph/object?source_key=k13", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["object"]["figures"] == [
        {"image": "fig-2", "url": "/api/v1/storage/books/18/figures/fig%202.png", "caption": "The image of a path",
         "page": 7, "updated_at": "2026-11-20T09:30:00Z"}]
    assert client.get("/api/game/graph/object?knowledge_id=10", headers=HEADERS).json()["object"]["figures"] == []
    assert client.keys == [("graph", "demo", 1)] * 2


def test_match_route(client):
    response = client.post("/api/game/graph/match", headers=HEADERS,
                           json={"objects": [{"source_key": "k13"}, {"source_key": "k50", "grimoire_id": 25}]})
    assert response.status_code == 200
    assert [o["knowledge_id"] for o in response.json()["objects"]] == [13, 50]
    too_many = client.post("/api/game/graph/match", headers=HEADERS,
                           json={"objects": [{"source_key": "k"}] * (game_graph.MATCH_MOST + 1)})
    assert too_many.status_code == 422 and too_many.json()["code"] == "invalid_request"


def test_route_refusals(client):
    both = client.get("/api/game/graph/object?knowledge_id=13&source_key=k13", headers=HEADERS)
    assert both.status_code == 422 and both.json()["code"] == "invalid_request"
    assert both.json()["errors"][0]["field"] == "knowledge_id"
    neither = client.get("/api/game/graph/uses", headers=HEADERS)
    assert neither.status_code == 422
    hidden = client.get("/api/game/graph/object?knowledge_id=60", headers=HEADERS)
    assert hidden.status_code == 404 and hidden.json()["code"] == "not_found"
    assert hidden.headers["cache-control"] == "no-store"
    assert client.get("/api/game/graph/section?section_id=400", headers=HEADERS).json()["code"] == "not_found"
    assert client.get("/api/game/graph/crystal?crystal_id=1", headers=HEADERS).status_code == 404
    client.graph.objects_by_id[51]["source_key"] = "k11"
    ambiguous = client.get("/api/game/graph/object?source_key=k11", headers=HEADERS)
    assert ambiguous.status_code == 409 and ambiguous.json()["code"] == "ambiguous"
    assert client.get("/api/game/graph/object?source_key=k11&grimoire_id=25", headers=HEADERS).status_code == 200
    budget = client.get("/api/game/graph/closure?knowledge_id=13&words=99", headers=HEADERS)
    assert budget.status_code == 422
    sideways = client.get("/api/game/graph/closure?knowledge_id=13&direction=sideways", headers=HEADERS)
    assert sideways.status_code == 422
    wide = client.get("/api/game/graph/around?knowledge_id=13&before=26", headers=HEADERS)
    assert wide.status_code == 422
    install = client.get("/api/game/graph/object?knowledge_id=13", headers={**HEADERS, "X-Install-Id": "bad id"})
    assert install.status_code == 422
    no_demo = client.get("/api/game/graph/object?knowledge_id=13", headers={"X-API-Key": "no-demo"})
    assert no_demo.status_code == 403 and no_demo.json()["code"] == "demo_access_required"


def test_the_key_is_checked_before_any_read(client):
    response = client.get("/api/game/graph/object?knowledge_id=13", headers={"X-API-Key": "no-demo"})
    assert response.status_code == 403
    assert client.graph.calls == []


# --- 0.0.20: answers that fit, and pages (C33) ------------------------------------------------

LONG = ("Let $X$ be a topological space and $f\\colon X\\to Y$ a continuous map onto a Hausdorff space $Y$; "
        "if every open cover of $X$ has a finite subcover, then the image $f(X)$ is compact and closed in $Y$, "
        "and $f$ is a closed map whenever $X$ is compact.")


def wide(users=300, members=0):
    """graph() with `users` objects of book 18 that each use 10, each its own crystal with a long statement, and
    `members` more members of 11's crystal in book 25."""
    g = graph()
    for n in range(users):
        g.obj(1000 + n, R, 111, "theorem", 20000 + n, name=f"Consequence {n}", label=f"Theorem 9.{n}",
              statement=LONG, order=5000 + n)
        g.uses(1000 + n, 10)
    for n in range(members):
        g.obj(5000 + n, M, 200, "definition", 9011, name=f"Connected, copy {n}", statement=LONG, order=10 + n)
    return g


def door_size(answer):
    """What the door hands an agent: json.dumps(answer, ensure_ascii=False)."""
    return len(json.dumps(answer, ensure_ascii=False))


def all_pages(read):
    """Every page of a paged read, from page 1 until `more` is false."""
    pages = [read(1)]
    while pages[-1]["more"]:
        pages.append(read(len(pages) + 1))
    return pages


def test_an_up_closure_at_5000_words_stays_under_its_character_cap():
    g = wide()
    obj = game_graph.resolve(g, knowledge_id=10)
    whole = game_graph.closure(g, obj, direction="up", budget=5000)
    assert door_size(whole) > 70000  # 0.0.19's answer, as in his run: too big for an agent
    pages = all_pages(lambda page: game_graph.closure(g, obj, direction="up", budget=5000, max_chars=30000,
                                                      page=page))
    assert len(pages) > 2 and all(door_size(answer) <= 30000 for answer in pages)
    assert [answer["page"] for answer in pages] == list(range(1, len(pages) + 1))
    ids = [c["crystal_id"] for answer in pages for c in answer["crystals"]]
    assert len(ids) == len(set(ids)) == 6 + 300
    assert ids[:len(whole["crystals"])] != [] and ids[0] == 9010


def test_closure_pages_cover_every_crystal_once_nearest_first():
    g = wide(users=120)
    obj = game_graph.resolve(g, knowledge_id=10)
    pages = all_pages(lambda page: game_graph.closure(g, obj, direction="up", budget=5000, max_chars=20000,
                                                      page=page))
    first = pages[0]
    ids = [c["crystal_id"] for answer in pages for c in answer["crystals"]]
    assert len(ids) == len(set(ids))
    assert set(ids) == {9010, 9011, 9012, 9013, 9014, 9031} | {20000 + n for n in range(120)}
    depths = [c["depth"] for answer in pages for c in answer["crystals"]]
    assert depths == sorted(depths)
    assert all(door_size(answer) <= 20000 for answer in pages)
    # `counted` counts what comes after the page, so the last page counts nothing
    assert pages[-1]["counted"] == []
    assert sum(c["crystals"] for c in first["counted"]) == len(ids) - len(first["crystals"])
    # compact: a book's title once under `books`, not in every shown object; the object asked about only named
    assert "book_title" not in first["crystals"][0]["shown"] and first["books"][str(R)] == "Topological Spaces"
    assert first["object"] == {"knowledge_id": 10, "source_key": "k10", "grimoire_id": R, "label": "Definition 1.1",
                               "name": "Topology", "type": "definition", "crystal_id": 9010}
    plain = game_graph.closure(g, obj, direction="up", budget=10000, page=1)
    assert plain["page"] == 1 and "books" not in plain and "book_title" in plain["crystals"][0]["shown"]


def test_closure_page_two_without_max_chars_shows_what_lies_past_the_budget():
    g = graph()
    obj = game_graph.resolve(g, knowledge_id=52)
    one = game_graph.closure(g, obj, reader_grimoire_id=R, budget=10)
    assert [c["crystal_id"] for c in one["crystals"]] == [9052]
    two = game_graph.closure(g, obj, reader_grimoire_id=R, budget=10, page=2)
    assert [c["crystal_id"] for c in two["crystals"]] == [9053, 9054]
    assert two["more"] is True and sum(c["crystals"] for c in two["counted"]) == 2
    past = game_graph.closure(g, obj, reader_grimoire_id=R, budget=10, page=9)
    assert past["crystals"] == [] and past["more"] is False


def test_a_crystal_with_many_members_comes_in_pages_with_the_readers_book_first():
    g = wide(users=0, members=700)
    whole = game_graph.crystal(g, 9011)
    assert whole["truncated"] is True and len(whole["members"]) == 500  # 0.0.19
    assert door_size(whole) > 100000
    pages = all_pages(lambda page: game_graph.crystal(g, 9011, reader_grimoire_id=R, max_chars=25000, page=page))
    first = pages[0]
    assert first["members"][0]["knowledge_id"] == 11  # the reader's book first (no preferred member here)
    assert "book_title" not in first["members"][0] and "crystal_id" not in first["members"][0]
    assert set(first["books"]) <= {str(R), str(M)}
    assert len(pages) > 2 and all(door_size(answer) <= 25000 for answer in pages)
    ids = [m["knowledge_id"] for answer in pages for m in answer["members"]]
    assert len(ids) == len(set(ids)) == 702


def test_used_by_comes_in_pages_within_the_cap():
    g = wide(users=650)
    obj = game_graph.resolve(g, knowledge_id=10)
    assert game_graph.arrows(g, obj, "used_by")["truncated"] is True  # 0.0.19 stops at 500
    pages = all_pages(lambda page: game_graph.arrows(g, obj, "used_by", max_chars=15000, page=page))
    assert all(door_size(answer) <= 15000 for answer in pages)
    ids = [r["knowledge_id"] for answer in pages for r in answer["results"]]
    assert len(ids) == len(set(ids)) == 650 + 3  # 11, 12 and 31 use 10 too
    assert pages[0]["books"] == {str(R): "Topological Spaces"}


def test_an_object_too_big_alone_is_cut_and_says_so():
    g = graph()
    g.obj(70, R, 111, "theorem", 9070, name="Huge", statement="word " * 20000, order=70)
    g.uses(70, 10)
    obj = game_graph.resolve(g, knowledge_id=10)
    pages = all_pages(lambda page: game_graph.closure(g, obj, direction="up", budget=10000, max_chars=5000,
                                                      page=page))
    assert all(door_size(answer) <= 5000 for answer in pages)
    huge = [c for answer in pages for c in answer["crystals"] if c["crystal_id"] == 9070]
    assert huge[0]["cut"] == ["statement"] and huge[0]["shown"]["statement"].endswith("[cut]")
    with pytest.raises(game_graph.TooSmall):
        game_graph.closure(g, obj, direction="up", max_chars=100)


def test_routes_take_max_chars_and_page(client):
    client.graph.__dict__.update(wide().__dict__)
    path = "/api/game/graph/closure?knowledge_id=10&direction=up&words=5000&paged=true"
    whole = client.get(path, headers=HEADERS).json()
    assert door_size(whole) > 70000 and "page" not in whole
    capped = client.get(path + "&max_chars=30000", headers=HEADERS)
    assert capped.status_code == 200 and door_size(capped.json()) <= 30000 and capped.json()["more"] is True
    second = client.get(path + "&max_chars=30000&page=2", headers=HEADERS).json()
    assert second["page"] == 2 and door_size(second) <= 30000
    assert not {c["crystal_id"] for c in second["crystals"]} & {c["crystal_id"] for c in capped.json()["crystals"]}
    for route in ("crystal?crystal_id=9011", "uses?knowledge_id=13", "used-by?knowledge_id=10"):
        answer = client.get(f"/api/game/graph/{route}&max_chars=3000&page=1&paged=true", headers=HEADERS)
        assert answer.status_code == 200 and door_size(answer.json()) <= 3000 and answer.json()["page"] == 1
    small = client.get(path + "&max_chars=1999", headers=HEADERS)
    assert small.status_code == 422 and small.json()["errors"][0]["field"].endswith("max_chars")
    assert client.get(path + "&page=0", headers=HEADERS).status_code == 422


# --- 0.0.20: one closure from several objects, cancelled branches left out (C57) ---------------

def crystals_of(answer):
    return [c["crystal_id"] for c in answer["crystals"]]


def test_one_closure_from_two_objects_with_one_crystal_left_out():
    g = graph()
    starts = [game_graph.resolve(g, knowledge_id=13), game_graph.resolve(g, knowledge_id=52)]
    both = game_graph.closure(g, starts[0], starts=starts, reader_grimoire_id=R)
    # one walk: both starts at depth 0, the crystal they share (9011, "Connected") found once
    assert crystals_of(both) == [9013, 9052, 9011, 9012, 9053, 9054, 9010]
    assert [c["depth"] for c in both["crystals"]] == [0, 0, 1, 1, 1, 1, 2]
    assert both["start_crystal_ids"] == [9013, 9052]
    assert [o["knowledge_id"] for o in both["objects"]] == [13, 52] and "object" not in both
    # cancel 9011: it is not entered, and 9010 stays because 9012 (kept) still leads to it
    no_connected = game_graph.closure(g, starts[0], starts=starts, reader_grimoire_id=R, leave_out=[9011])
    assert crystals_of(no_connected) == [9013, 9052, 9012, 9053, 9054, 9010]
    assert 9011 not in no_connected["crystals"][0]["next"] and no_connected["left_out"] == [9011]
    # cancel 9011 and 9012: nothing kept leads to 9010 any more, so it goes too
    neither = game_graph.closure(g, starts[0], starts=starts, reader_grimoire_id=R, leave_out=[9011, 9012])
    assert crystals_of(neither) == [9013, 9052, 9053, 9054]
    # a start's own crystal is never left out
    kept = game_graph.closure(g, starts[0], starts=starts, reader_grimoire_id=R, leave_out=[9052])
    assert crystals_of(kept) == crystals_of(both) and kept["left_out"] == []


def test_the_shared_closure_is_not_the_two_closures_glued():
    g = graph()
    a = game_graph.closure(g, game_graph.resolve(g, knowledge_id=13), reader_grimoire_id=R)
    b = game_graph.closure(g, game_graph.resolve(g, knowledge_id=52), reader_grimoire_id=R)
    starts = [game_graph.resolve(g, knowledge_id=13), game_graph.resolve(g, knowledge_id=52)]
    both = game_graph.closure(g, starts[0], starts=starts, reader_grimoire_id=R)
    glued = crystals_of(a) + crystals_of(b)
    assert len(glued) > len(set(glued))  # asked one by one, the shared crystals come twice
    assert sorted(crystals_of(both)) == sorted(set(glued))
    assert both["words"]["walked"] < a["words"]["walked"] + b["words"]["walked"]


def test_the_closure_route_takes_objects_and_leave_out(client):
    base = "/api/game/graph/closure?reader_grimoire_id=18&paged=true"
    commas = client.get(base + "&objects=13,52&leave_out=9011", headers=HEADERS)
    assert commas.status_code == 200, commas.text
    assert crystals_of(commas.json()) == [9013, 9052, 9012, 9053, 9054, 9010]
    repeated = client.get(base + "&objects=13&objects=52&leave_out=9011&leave_out=9012", headers=HEADERS)
    assert crystals_of(repeated.json()) == [9013, 9052, 9053, 9054] and repeated.json()["left_out"] == [9011, 9012]
    assert client.keys == [("graph", "demo", 1)] * 2
    one = client.get(base + "&knowledge_id=13&leave_out=9012", headers=HEADERS).json()
    assert one["object"]["knowledge_id"] == 13 and 9012 not in crystals_of(one)
    missing = client.get(base + "&objects=13,60,99", headers=HEADERS)
    assert missing.status_code == 404 and missing.json()["detail"].endswith(": 60, 99")
    both = client.get(base + "&objects=13&knowledge_id=13", headers=HEADERS)
    assert both.status_code == 422 and both.json()["errors"][0]["field"] == "objects"
    bad = client.get(base + "&objects=13,x", headers=HEADERS)
    assert bad.status_code == 422 and bad.json()["errors"][0]["field"] == "objects"
    many = client.get(base + "&objects=" + ",".join(str(n) for n in range(1, 102)), headers=HEADERS)
    assert many.status_code == 422
    capped = client.get(base + "&objects=13,52&max_chars=2500&paged=true", headers=HEADERS)
    assert capped.status_code == 200 and door_size(capped.json()) <= 2500


# --- 0.0.20: the whole support component, the cut being the size only (C60) ----------------------

def supported(lemmas=40, working="w"):
    """graph() with `lemmas` more supporting lemmas of 13, each with a working."""
    g = graph()
    for n in range(lemmas):
        g.obj(300 + n, R, 111, "supporting_lemma", 9300 + n, name=f"Step {n}", statement=LONG, working=working,
              order=100 + n)
        g.supports(300 + n, 13)
    return g


def test_the_load_gives_the_whole_component_past_24_members():
    g = supported(40, working=LONG * 3)
    obj = game_graph.resolve(g, knowledge_id=13)
    old = game_graph.load(g, obj)
    assert len(old["component"]) == 23 and old["component_truncated"] is True  # 0.0.19, as the tutor's MEMBERS
    pages = all_pages(lambda page: game_graph.load(g, obj, max_chars=40000, page=page))
    assert all(door_size(answer) <= 40000 for answer in pages) and len(pages) > 1
    members = [m["knowledge_id"] for answer in pages for m in answer["component"]]
    assert len(members) == len(set(members)) == 43 == pages[0]["component_size"]
    assert set(members) == {12, 31, 14} | {300 + n for n in range(40)}
    assert pages[0]["component_truncated"] is False
    dependencies = [d["knowledge_id"] for answer in pages for d in answer["dependencies"]]
    assert dependencies == [10, 11] and pages[0]["dependencies_size"] == 2
    # each page says how much is still to come
    first = pages[0]
    assert first["later"]["component"] == 43 - len(first["component"])
    assert pages[-1]["later"] == {"component": 0, "dependencies": 0}
    assert first["object"]["working"] == "*Proof.* w13" and "book_title" not in first["object"]
    assert pages[1]["object"]["knowledge_id"] == 13 and "working" not in pages[1]["object"]


def test_a_long_working_is_cut_and_the_load_says_so():
    g = supported(2, working="step " * 30000)
    obj = game_graph.resolve(g, knowledge_id=13)
    pages = all_pages(lambda page: game_graph.load(g, obj, max_chars=20000, page=page))
    assert all(door_size(answer) <= 20000 for answer in pages)
    cut = [m for answer in pages for m in answer["component"] if m.get("cut")]
    assert {m["knowledge_id"] for m in cut} == {300, 301}
    assert all(m["cut"] == ["working"] and m["working"].endswith("[cut]") for m in cut)


def test_a_crystal_member_too_big_alone_is_cut():
    g = graph()
    g.obj(71, M, 200, "definition", 9011, name="Wordy", statement="word " * 20000, order=71)
    pages = all_pages(lambda page: game_graph.crystal(g, 9011, max_chars=4000, page=page))
    assert all(door_size(answer) <= 4000 for answer in pages)
    wordy = [m for answer in pages for m in answer["members"] if m["knowledge_id"] == 71]
    assert wordy[0]["cut"] == ["statement"] and wordy[0]["statement"].endswith("[cut]")


def test_the_object_route_takes_max_chars_and_page(client):
    client.graph.__dict__.update(supported(40).__dict__)
    old = client.get("/api/game/graph/object?knowledge_id=13", headers=HEADERS).json()
    assert len(old["component"]) == 23 and "component_size" not in old
    first = client.get("/api/game/graph/object?knowledge_id=13&max_chars=40000&paged=true", headers=HEADERS)
    assert first.status_code == 200 and first.json()["component_size"] == 43
    assert door_size(first.json()) <= 40000
    whole = client.get("/api/game/graph/object?knowledge_id=13&page=1&paged=true", headers=HEADERS).json()
    assert len(whole["component"]) == 43 and whole["more"] is False


# --- 0.0.20: reads that do not grow with the number of books (C56) ---------------------------------

def in_many_books(books=300):
    """graph() with `books` more visible books, each holding a member of 11's crystal (9011, "Connected")."""
    g = graph()
    for n in range(books):
        g.book(1000 + n, f"Book {n}")
        g.sec(10000 + n, 1000 + n, "1", "Chapter")
        g.obj(20000 + n, 1000 + n, 10000 + n, "definition", 9011, name=f"Connected {n}", order=1)
    return g


def test_the_walk_reads_what_it_follows_not_every_books_members():
    few, many = graph(), in_many_books(300)
    for start in (13, 52):
        answers = []
        for g in (few, many):
            g.member_rows = 0
            answers.append(game_graph.closure(g, game_graph.resolve(g, knowledge_id=start), reader_grimoire_id=R))
        assert crystals_of(answers[0]) == crystals_of(answers[1])
        assert [c["followed"] for c in answers[0]["crystals"]] == [c["followed"] for c in answers[1]["crystals"]]
        # 0.0.19 read every member of 9011 at each walk: 300 rows more for the 300 books that hold it
        assert many.member_rows - few.member_rows == 0


def test_a_crystal_reads_a_slice_of_its_members_not_all_of_them():
    g = wide(users=0, members=2000)
    g.member_rows = 0
    first = game_graph.crystal(g, 9011, reader_grimoire_id=R, max_chars=25000)
    assert first["crystal_size"] == 2002 and first["more"] is True
    assert first["members"][0]["knowledge_id"] == 11
    assert g.member_rows <= game_graph.ROWS_A_READ  # 0.0.19 read all 2,002
    g.member_rows = 0
    old = game_graph.crystal(g, 9011)  # no new parameter: 0.0.19's answer, from the first 500 alone
    assert old["crystal_size"] == 2002 and old["truncated"] is True and len(old["members"]) == 500
    assert g.member_rows == 500


def test_the_member_queries_keep_their_books_and_order():
    cur = RecordingCursor()
    source = SqlGraph(cur)
    source.book_members([9011, 9012], [25, 18, 25])
    sql, params = cur.statements[0]
    assert "s.grimoire_id = ANY(%s) AND k.knowledge_crystal_id = ANY(%s)" in sql and params == ([18, 25], [9011, 9012])
    source.members_page(9011, 18, 500, 500)
    sql, params = cur.statements[1]
    assert "s.grimoire_id IS NOT DISTINCT FROM %s DESC" in sql and "OFFSET %s LIMIT %s" in sql
    assert params == (9011, 18, 500, 500)
    source.first_members([9011])
    assert "DISTINCT ON (k.knowledge_crystal_id, k.type = 'reference')" in cur.statements[2][0]


# --- 0.0.20: the object's figures in a load that comes in pages -----------------------------------

def figured(g, knowledge_id=13):
    """g with two figures of the object."""
    g.figure(knowledge_id, "fig-2", "The image of a path", "books/18/figures/fig 2.png", page=7)
    g.figure(knowledge_id, "fig-9", None, "books/18/figures/fig-9.png", page="vii")
    return g


def figure_reads(g):
    return [call for call in g.calls if call.startswith("figures")]


def test_a_paged_load_gives_the_figures_with_the_object_on_page_1_alone():
    g = figured(supported(120))
    obj = game_graph.resolve(g, knowledge_id=13)
    figures = game_graph.load(g, obj)["object"]["figures"]
    assert [figure["image"] for figure in figures] == ["fig-2", "fig-9"]
    for max_chars in (None, 6000):
        g.calls.clear()
        pages = all_pages(lambda page: game_graph.load(g, obj, max_chars=max_chars, page=page))
        assert len(pages) > 1
        # Page 1 gives the object in full, so its figures, whole and as the plain load gives them. Later pages
        # only name the object. With max_chars each page reads them, one query, to lay out page 1 as page 1 was.
        assert pages[0]["object"]["figures"] == figures
        assert all("figures" not in answer["object"] for answer in pages[1:])
        assert figure_reads(g) == ["figures:13"] * (1 if max_chars is None else len(pages))
        assert all("figures" not in item for answer in pages for item in answer["component"] + answer["dependencies"])
        assert max_chars is None or all(door_size(answer) <= max_chars for answer in pages)


def test_a_paged_load_of_an_object_without_figures_says_so_only_without_max_chars():
    g = supported(40)
    obj = game_graph.resolve(g, knowledge_id=13)
    assert game_graph.load(g, obj, page=1)["object"]["figures"] == []
    # With max_chars an empty list is left out, so the answer and where its pages break stay 0.0.20's.
    capped = all_pages(lambda page: game_graph.load(g, obj, max_chars=6000, page=page))
    assert len(capped) > 1 and all("figures" not in answer["object"] for answer in capped)


def test_the_figures_are_never_cut_and_stay_when_the_object_is_only_named():
    g = figured(graph())
    g.objects_by_id[13]["working"] = "step " * 30000
    obj = game_graph.resolve(g, knowledge_id=13)
    figures = game_graph.load(g, obj)["object"]["figures"]
    cut = game_graph.load(g, obj, max_chars=20000)
    assert door_size(cut) <= 20000 and cut["object"]["cut"] == ["working"]
    assert cut["object"]["figures"] == figures
    # Caps too small for the object even cut: it is named, with its figures whole, or the 422 says what fits.
    lone = figured(graph(), 10)
    ten = game_graph.resolve(lone, knowledge_id=10)
    figures = game_graph.load(lone, ten)["object"]["figures"]
    named = 0
    for max_chars in range(400, 2000, 10):
        try:
            answer = game_graph.load(lone, ten, max_chars=max_chars)
        except game_graph.TooSmall as exc:
            assert exc.needed > max_chars
            continue
        assert door_size(answer) <= max_chars and answer["object"]["figures"] == figures
        if "statement" not in answer["object"]:
            assert set(answer["object"]) == set(game_graph._REFERENCE_KEYS) | {"figures"}
            named += 1
    assert named


def test_the_objects_figures_are_read_alone_however_many_books_have_pictures():
    few, many = figured(graph(), 11), figured(in_many_books(300), 11)
    for n in range(300):  # each other book's copy of "Connected" has a picture too
        many.figure(20000 + n, f"fig-{n}", f"Connected {n}", f"books/{1000 + n}/figures/fig-{n}.png")
    for variant in ({}, {"page": 1}, {"max_chars": 6000, "page": 1}):
        answers = []
        for g in (few, many):
            g.calls.clear()
            g.figure_rows_read = 0
            answer = game_graph.load(g, game_graph.resolve(g, knowledge_id=11), **variant)
            assert figure_reads(g) == ["figures:11"] and g.figure_rows_read == 2, variant
            answer["object"].pop("crystal_size")  # counts the 300 books' copies, as in 0.0.19
            answers.append(answer)
        assert answers[0] == answers[1], variant
        assert [figure["image"] for figure in answers[0]["object"]["figures"]] == ["fig-2", "fig-9"]


def test_the_object_route_gives_the_figures_on_its_first_page(client):
    client.graph.__dict__.update(figured(supported(40)).__dict__)
    first = client.get("/api/game/graph/object?knowledge_id=13&max_chars=6000&paged=true", headers=HEADERS).json()
    assert [figure["image"] for figure in first["object"]["figures"]] == ["fig-2", "fig-9"]
    assert first["more"] is True and door_size(first) <= 6000
    second = client.get("/api/game/graph/object?knowledge_id=13&max_chars=6000&page=2&paged=true",
                        headers=HEADERS).json()
    assert second["page"] == 2 and "figures" not in second["object"]
    assert client.keys == [("graph", "demo", 1)] * 2


# --- 0.0.20: max_chars and page act only with paged=true (the independent read, 29 November) ------

# The six sized routes, each as a door built before 0.0.20 asks it; such a door already sends max_chars and page.
SIZED = [
    "/api/game/graph/object?knowledge_id=13",
    "/api/game/graph/crystal?crystal_id=9011&reader_grimoire_id=18",
    "/api/game/graph/uses?knowledge_id=13",
    "/api/game/graph/used-by?knowledge_id=10",
    "/api/game/graph/closure?knowledge_id=10&direction=up&words=5000",
    "/api/game/graph/closure?knowledge_id=52&reader_grimoire_id=18&direction=down",
]


@pytest.mark.parametrize("path", SIZED)
def test_without_paged_max_chars_and_page_are_ignored_whole_as_0_0_19_ignores_them(client, path):
    # 0.0.19 knows neither parameter, so it gives its whole answer whatever they hold. Without paged=true 0.0.20
    # answers the same to the character: its answer without the parameters, which is 0.0.19's plus `figures`.
    client.graph.__dict__.update(wide(users=650, members=700).__dict__)
    plain = client.get(path, headers=HEADERS)
    assert plain.status_code == 200 and "page" not in plain.json() and "more" not in plain.json()
    for extra in ("&max_chars=32000&page=1", "&max_chars=3000&page=2", "&page=7", "&max_chars=2000",
                  "&max_chars=1&page=0", "&max_chars=999999&page=100001", "&max_chars=x&page=-3",
                  "&paged=false&max_chars=3000&page=2"):
        response = client.get(path + extra, headers=HEADERS)
        assert response.status_code == 200, (extra, response.text)
        assert response.text == plain.text, extra


def test_with_paged_max_chars_and_page_act_and_are_checked(client):
    client.graph.__dict__.update(wide().__dict__)
    path = "/api/game/graph/closure?knowledge_id=10&direction=up&words=5000&paged=true"
    first = client.get(path + "&max_chars=30000", headers=HEADERS)
    assert first.status_code == 200 and first.json()["page"] == 1 and first.json()["more"] is True
    assert door_size(first.json()) <= 30000
    second = client.get(path + "&max_chars=30000&page=2", headers=HEADERS).json()
    assert second["page"] == 2 and not {c["crystal_id"] for c in second["crystals"]} & {
        c["crystal_id"] for c in first.json()["crystals"]}
    for bad, field in (("&max_chars=1999", "max_chars"), ("&max_chars=200001", "max_chars"),
                       ("&max_chars=x", "max_chars"), ("&max_chars=%C2%B2", "max_chars"), ("&page=0", "page"),
                       ("&page=100001", "page"), ("&page=", "page")):
        response = client.get(path + bad, headers=HEADERS)
        assert response.status_code == 422, bad
        assert response.json()["code"] == "invalid_request" and response.json()["errors"][0]["field"] == f"query.{field}"
    for value in ("1", "yes", "on"):  # FastAPI's spellings of true
        assert client.get(path.replace("paged=true", f"paged={value}") + "&page=2", headers=HEADERS).json()["page"] == 2
    unclear = client.get(path.replace("paged=true", "paged=maybe"), headers=HEADERS)
    assert unclear.status_code == 422 and unclear.json()["errors"][0]["field"] == "query.paged"


# --- 0.0.20: without paged=true, every parameter 0.0.20 adds to a sized route is ignored (the second read) -------

# Each sized route as a door built before 0.0.20 may ask it, with what 0.0.20 adds to that route: a list of the
# fragments a door may send for each added parameter, good values first, then bad ones. 0.0.19 ignores them all. A
# door built before 0.0.20 sends objects and leave_out to the closure, and on 0.0.19's 422 for objects alone it
# walks each object itself and leaves the branches out itself.
_SIZE = {"max_chars": ["max_chars=32000", "max_chars=3000", "max_chars=x", "max_chars=1"],
         "page": ["page=2", "page=1", "page=0", "page=-3"]}
_STARTS = {"objects": ["objects=13,52", "objects=13&objects=52", "objects=10", "objects=x", "objects=%C2%B2",
                       "&".join(f"objects={n}" for n in range(1, 102)), "objects="],
           "leave_out": ["leave_out=9011", "leave_out=9011,9012&leave_out=9013", "leave_out=x",
                         "&".join(f"leave_out={n}" for n in range(1, 502))]}
ADDED = [
    ("/api/game/graph/object?knowledge_id=13", _SIZE),
    ("/api/game/graph/crystal?crystal_id=9011", {**_SIZE, "reader_grimoire_id": [
        "reader_grimoire_id=18", "reader_grimoire_id=25", "reader_grimoire_id=0", "reader_grimoire_id=x"]}),
    ("/api/game/graph/crystal?knowledge_id=13", {**_SIZE, "reader_grimoire_id": ["reader_grimoire_id=18"]}),
    ("/api/game/graph/uses?knowledge_id=13", _SIZE),
    ("/api/game/graph/used-by?knowledge_id=10", _SIZE),
    ("/api/game/graph/closure?knowledge_id=10&direction=up&words=300", {**_SIZE, **_STARTS}),
    ("/api/game/graph/closure?knowledge_id=52&reader_grimoire_id=18&direction=down&words=100", {**_SIZE, **_STARTS}),
    ("/api/game/graph/closure?direction=down&reader_grimoire_id=18", {**_SIZE, **_STARTS}),  # objects alone
]


def _with_added(added):
    """Every way the test sends a route's added parameters: each fragment alone, every set of the parameters
    together (their first fragments), and all of them at once with their last, bad, fragments."""
    names = sorted(added)
    asked = [[fragment] for name in names for fragment in added[name]]
    for size in range(2, len(names) + 1):
        asked += [[added[name][0] for name in chosen] for chosen in itertools.combinations(names, size)]
    asked.append([added[name][-1] for name in names])
    return asked


@pytest.mark.parametrize("path, added", ADDED, ids=[path.split("graph/")[1] for path, _ in ADDED])
def test_without_paged_every_added_parameter_is_ignored_and_the_answer_is_the_one_without_them(client, path, added):
    # The second read: without paged=true, objects and leave_out still acted on the closure and turned its pages on
    # while the door's page was dropped, so an old door got half the crystals and page 1 again and again. Now the
    # answer, status and body, is the answer to the same request with every parameter 0.0.20 adds removed.
    client.graph.__dict__.update(wide(users=650, members=700).__dict__)
    for switch in ("", "&paged=false", "&paged=Off", "&paged=maybe"):  # left out, two spellings of false, refused
        without = client.get(path + switch, headers=HEADERS)
        for fragments in _with_added(added):
            asked = path + switch + "".join("&" + fragment for fragment in fragments)
            response = client.get(asked, headers=HEADERS)
            assert (response.status_code, response.text) == (without.status_code, without.text), asked[:160]
    assert client.get(path, headers=HEADERS).status_code == (422 if "?direction" in path else 200)


def test_with_paged_the_added_parameters_act_as_built(client):
    client.graph.__dict__.update(wide(users=650, members=700).__dict__)
    crystal = "/api/game/graph/crystal?crystal_id=9011&reader_grimoire_id=25"
    ordered = [m["knowledge_id"] for m in client.get(crystal + "&paged=true", headers=HEADERS).json()["members"]]
    plain = [m["knowledge_id"] for m in client.get(crystal, headers=HEADERS).json()["members"]]
    assert ordered != plain and ordered[0] == 51  # book 25's member first, as the reader's book asks
    refused = client.get("/api/game/graph/crystal?crystal_id=9011&reader_grimoire_id=0&paged=y", headers=HEADERS)
    assert refused.status_code == 422 and refused.json()["errors"][0]["field"] == "query.reader_grimoire_id"
    closure = "/api/game/graph/closure?reader_grimoire_id=18&objects=13,52&leave_out=9011"
    walked = client.get(closure + "&paged=T", headers=HEADERS)
    assert walked.status_code == 200 and walked.json()["left_out"] == [9011] and walked.json()["page"] == 1
    assert client.get(closure, headers=HEADERS).status_code == 422  # objects alone, as 0.0.19 answers
    many = client.get("/api/game/graph/closure?reader_grimoire_id=18&paged=yes&"
                      + "&".join(f"objects={n}" for n in range(1, 102)), headers=HEADERS)
    assert many.status_code == 422 and many.json()["errors"][0]["field"] == "query.objects"


# --- 0.0.20: pages that meet, whichever page is asked (the independent read, 29 November) ---------

PROOF = ("Let $x\\in X$ and choose an open set $U\\ni x$ with $f(U)\\subseteq V$; then by the lemma the family "
         "covers $X$, and a finite subfamily does too. ")


def load_items(answer):
    return ([("component", m["knowledge_id"]) for m in answer["component"]]
            + [("dependencies", d["knowledge_id"]) for d in answer["dependencies"]])


def test_the_objects_pages_give_every_item_once_when_its_proof_is_long():
    # A real proof makes page 1, which gives the object in full, far bigger than a later page, which names it. Each
    # request lays out every page before it, so each page must be laid out in its own frame's room: page 1 in page
    # 1's, the rest in the later pages'. The tests' other proofs are a few words, which hid it.
    g = graph()
    g.objects_by_id[13]["working"] = PROOF * 110  # about 15,000 characters
    for n in range(30):
        g.obj(400 + n, R, 111, "supporting_lemma", 9400 + n, name=f"Lemma {n}", label=f"Lemma 4.{n}",
              statement=f"Step {n} of the proof.", working=PROOF * 10, order=200 + n)
        g.supports(400 + n, 13)
    for n in range(20):
        g.obj(500 + n, R, 111, "definition", 9500 + n, name=f"Definition {n}", statement="A definition " * 10,
              order=300 + n)
        g.uses(13, 500 + n)
    obj = game_graph.resolve(g, knowledge_id=13)
    [whole] = all_pages(lambda page: game_graph.load(g, obj, page=page))  # one page: under 100 items
    expected = load_items(whole)
    assert len(expected) == 3 + 30 + 2 + 20
    for max_chars in (12000, 20000, 32000, 50000):
        pages = all_pages(lambda page: game_graph.load(g, obj, max_chars=max_chars, page=page))
        given = []
        for answer in pages:
            given += load_items(answer)
            left = expected[len(given):]
            assert answer["later"] == {"component": sum(kind == "component" for kind, _ in left),
                                       "dependencies": sum(kind == "dependencies" for kind, _ in left)}, max_chars
            assert door_size(answer) <= max_chars
        assert given == expected, (max_chars, [item for item in expected if item not in given])
        assert len(pages) > 1 and pages[0]["object"]["working"].startswith("Let $x")


def test_a_page_number_with_one_more_digit_moves_no_item():
    # Every frame holds "page": n, and page 10's is one character wider than page 9's. Laid out in its own room,
    # page 10 put pages 1 to 9 one character tighter, and where page 9 had filled its room it started inside page
    # 9. The reader's digit_edge.py found 34 caps of 2,000 that gave members twice; these are eight of them.
    g = graph()
    for n in range(300):
        g.obj(3000 + n, R, 111, "exercise", 9700, name=f"Exercise {n}", label=f"Exercise {n}",
              statement="Show that it is compact " * (1 + n % 5), order=1000 + n)
    expected = [3000 + n for n in range(300)]
    for max_chars in (2028, 2127, 2143, 2235, 2287, 2408, 2426, 2450):
        pages = all_pages(lambda page: game_graph.crystal(g, 9700, max_chars=max_chars, page=page))
        assert len(pages) > 10 and all(door_size(answer) <= max_chars for answer in pages)
        assert [m["knowledge_id"] for answer in pages for m in answer["members"]] == expected, max_chars
        assert game_graph.crystal(g, 9700, max_chars=max_chars, page=len(pages) + 1)["members"] == []


def test_odd_ids_in_objects_and_leave_out_answer_422_not_500(client):
    # str.isdigit() is true for "²" and other digits int() refuses, and int() refuses a run of more than 4,300
    # digits: each ended in an unhandled ValueError (the reader's routes_check.py).
    base = "/api/game/graph/closure?direction=down&reader_grimoire_id=18&paged=true"
    for query, field in (("&objects=%C2%B2", "objects"), ("&objects=13,%D9%A1%D9%A2", "objects"),
                         ("&objects=" + "9" * 5000, "objects"), ("&objects=" + "0" * 11 + "13", "objects"),
                         ("&knowledge_id=13&leave_out=%C2%B2", "leave_out"),
                         ("&knowledge_id=13&leave_out=9011," + "1" * 5000, "leave_out")):
        response = client.get(base + query, headers=HEADERS)
        assert response.status_code == 422, query[:40]
        assert response.json()["code"] == "invalid_request" and response.json()["errors"][0]["field"] == field
    assert client.get(base + "&objects=0013,52", headers=HEADERS).status_code == 200  # ten digits or fewer


# --- put-after placement (30 November 2026) ---------------------------------------------------------

def place_book(g, pointers):
    """Store book R's placement as put_after.refresh does, from its printed order: pointers {exercise: named}."""
    rows = [{"id": i, "type": g.objects_by_id[i]["type"], "section_id": g.objects_by_id[i]["section_id"],
             "put_after": pointers.get(i)} for i in g._book_order(R)]
    g.place(R, put_after.placement(rows))


def add_exercise(g):
    """Two objects more in book 18: 32, an exercise printed last in the detached proofs' section (121, chapter
    120) that supports and uses definition 10 (section 101, chapter 100); and 33, a remark of section 111
    printed after 14, sharing crystal 9032 with 32."""
    g.obj(32, R, 121, "exercise", 9032, name="Open sets exercise", statement="Show a topology", order=32)
    g.obj(33, R, 111, "remark", 9032, name="On the exercise", statement="Exercises", order=14.5)
    g.supports(32, 10)
    g.uses(32, 10)


def placed_graph(placed=True):
    """graph() with add_exercise's objects; with placed, book 18 holds the placement that puts 32 after 10."""
    g = graph()
    add_exercise(g)
    if placed:
        place_book(g, {32: 10})
    return g


def test_a_placed_exercise_stands_after_its_object_in_its_section_for_every_position():
    printed, placed = placed_graph(False), placed_graph()
    assert printed._book_order(R)[:3] == [10, 11, 12] and printed._book_order(R)[-1] == 32
    assert placed._book_order(R)[:3] == [10, 32, 11] and placed._book_order(R)[-1] == 31
    assert game_graph.resolve(printed, knowledge_id=32)["section_id"] == 121
    assert game_graph.resolve(placed, knowledge_id=32)["section_id"] == 101  # the reader meets it in 10's section
    assert game_graph.resolve(placed, knowledge_id=31)["section_id"] == 121  # every other object as printed
    assert placed.positions(R, [32, 11, 31]) == ({32: 2, 11: 3, 31: 24}, 24)


def test_the_load_measures_away_and_far_in_placed_order_and_chapter():
    p = placed_graph(False)
    printed = game_graph.load(p, game_graph.resolve(p, knowledge_id=10))
    [member] = printed["component"]
    assert (member["knowledge_id"], member["why"], member["section_id"]) == (32, "supports", 121)
    assert member["away"] == {"objects": 23, "direction": "later", "chapter": "3, Proofs"} and member["far"] is True
    g = placed_graph()
    placed = game_graph.load(g, game_graph.resolve(g, knowledge_id=10))
    [member] = placed["component"]
    assert member["section_id"] == 101
    assert member["away"] == {"objects": 1, "direction": "later", "chapter": ""} and member["far"] is False
    assert placed["object"]["position"] == 1 and placed["object"]["book_count"] == 24
    own = game_graph.load(g, game_graph.resolve(g, knowledge_id=32))
    assert (own["object"]["position"], own["object"]["section_id"]) == (2, 101)
    paged = game_graph.load(g, game_graph.resolve(g, knowledge_id=32), page=1)
    assert (paged["object"]["position"], paged["object"]["section_id"]) == (2, 101)


def test_around_and_the_sections_follow_the_placement():
    printed, g = placed_graph(False), placed_graph()
    before = game_graph.around(printed, game_graph.resolve(printed, knowledge_id=11), 2, 2)
    assert [o["knowledge_id"] for o in before["before"]] == [10]
    answer = game_graph.around(g, game_graph.resolve(g, knowledge_id=11), 2, 2)
    assert [(o["knowledge_id"], o["position"]) for o in answer["before"]] == [(10, 1), (32, 2)]
    assert [(o["knowledge_id"], o["position"]) for o in answer["after"]] == [(12, 4), (13, 5)]
    assert answer["object"]["position"] == 3 and answer["book_count"] == 24
    assert [(o["knowledge_id"], o["position"]) for o in game_graph.section(printed, 101)["objects"]] == [(10, 1)]
    assert [(o["knowledge_id"], o["position"]) for o in game_graph.section(g, 101)["objects"]] == [(10, 1), (32, 2)]
    assert [(o["knowledge_id"], o["position"]) for o in game_graph.section(printed, 121)["objects"]] == [
        (31, 23), (32, 24)]
    assert [(o["knowledge_id"], o["position"]) for o in game_graph.section(g, 121)["objects"]] == [(31, 24)]
    assert game_graph.section(g, 101)["objects"][1]["section_id"] == 101


def test_used_by_crystal_and_closure_list_a_book_in_placed_order():
    printed, g = placed_graph(False), placed_graph()
    ten = game_graph.resolve(g, knowledge_id=10)
    assert [r["knowledge_id"] for r in game_graph.arrows(printed, ten, "used_by")["results"]] == [11, 12, 31, 32]
    assert [r["knowledge_id"] for r in game_graph.arrows(g, ten, "used_by")["results"]] == [32, 11, 12, 31]
    paged = game_graph.arrows(g, ten, "used_by", max_chars=20000)
    assert [r["knowledge_id"] for r in paged["results"]] == [32, 11, 12, 31]
    assert [m["knowledge_id"] for m in game_graph.crystal(printed, 9032)["members"]] == [33, 32]
    assert [m["knowledge_id"] for m in game_graph.crystal(g, 9032)["members"]] == [32, 33]
    assert [m["knowledge_id"] for m in game_graph.crystal(g, 9032, page=1)["members"]] == [32, 33]
    start = game_graph.closure(printed, game_graph.resolve(printed, knowledge_id=32))["crystals"][0]
    assert (start["reader_members"], start["followed"], start["shown"]["knowledge_id"]) == ([33, 32], [33, 32], 33)
    start = game_graph.closure(g, game_graph.resolve(g, knowledge_id=32))["crystals"][0]
    assert (start["reader_members"], start["followed"], start["shown"]["knowledge_id"]) == ([32, 33], [32, 33], 32)


def test_another_book_reads_as_before_when_one_book_is_placed():
    printed, g = placed_graph(False), placed_graph()
    for source in (printed, g):
        assert [(m["knowledge_id"], m["default"]) for m in game_graph.crystal(source, 9013)["members"]] == [
            (50, True), (13, False)]
        assert game_graph.around(source, game_graph.resolve(source, knowledge_id=53), 1, 1)["object"]["position"] == 3
    assert game_graph.closure(printed, game_graph.resolve(printed, knowledge_id=52), reader_grimoire_id=M) == \
        game_graph.closure(g, game_graph.resolve(g, knowledge_id=52), reader_grimoire_id=M)


def test_the_section_route_by_object_opens_the_section_the_reader_meets_it_in(client):
    g = client.graph
    add_exercise(g)
    assert client.get("/api/game/graph/section?knowledge_id=32", headers=HEADERS).json()["section"]["section_id"] == 121
    place_book(g, {32: 10})
    answer = client.get("/api/game/graph/section?knowledge_id=32", headers=HEADERS).json()
    assert answer["section"]["section_id"] == 101
    assert [(o["knowledge_id"], o["position"]) for o in answer["objects"]] == [(10, 1), (32, 2)]
    shown = client.get("/api/game/graph/object?knowledge_id=32", headers=HEADERS).json()
    assert shown["object"]["section_id"] == 101 and shown["object"]["position"] == 2
    around = client.get("/api/game/graph/around?knowledge_id=11&before=1&after=0", headers=HEADERS).json()
    assert [o["knowledge_id"] for o in around["before"]] == [32]


def test_every_order_and_section_in_the_sql_is_the_placed_one():
    assert game_graph._ORDER.startswith("k.placed_order NULLS LAST, ")
    assert game_graph._ORDER.endswith(put_after.PRINTED_ORDER) and put_after.PRINTED_ORDER in book_read._OBJECTS
    section = "COALESCE(k.placed_section_id, k.section_id) AS section_id"
    order = " ".join(game_graph._ORDER.split())
    calls = {
        "find": lambda s: s.find(knowledge_id=1),
        "objects": lambda s: s.objects([1], working=True),
        "positions": lambda s: s.positions(18, [1]),
        "window": lambda s: s.window(18, 1, 5),
        "section_objects": lambda s: s.section_objects(18, 3, 10),
        "book_members": lambda s: s.book_members([9], [18]),
        "first_members": lambda s: s.first_members([9]),
        "members_page": lambda s: s.members_page(9, 18, 0, 500),
    }
    for name, call in calls.items():
        cur = RecordingCursor()
        call(SqlGraph(cur))
        [(sql, _)] = cur.statements
        if name in ("find", "objects", "positions", "window", "section_objects"):
            assert section in sql, name
            assert "k.section_id AS section_id" not in sql, name
        if name not in ("find", "objects"):
            assert order in sql, name
    cur = RecordingCursor()
    SqlGraph(cur).section_objects(18, 3, 10)
    assert "ranked WHERE section_id = %s" in cur.statements[0][0]  # the placed section, from _RANKED


# --- put-after placement of a hint (30 November 2026) ----------------------------------------------

def test_a_hint_placed_after_a_placed_exercise_stands_after_it_in_its_section_on_every_route(client):
    g = client.graph
    add_exercise(g)
    # 34, a hint (type advice) printed last in the detached proofs' section, naming the exercise 32
    g.obj(34, R, 121, "advice", 9034, name="Hint", statement="Think of the open sets", order=34)
    assert game_graph.resolve(g, knowledge_id=34)["section_id"] == 121 and g.positions(R, [34]) == ({34: 25}, 25)
    place_book(g, {32: 10, 34: 32})
    assert g._book_order(R)[:4] == [10, 32, 34, 11]
    assert game_graph.resolve(g, knowledge_id=34)["section_id"] == 101  # 10's section, through 32
    assert g.positions(R, [34, 11, 31]) == ({34: 3, 11: 4, 31: 25}, 25)
    answer = client.get("/api/game/graph/section?knowledge_id=34", headers=HEADERS).json()
    assert answer["section"]["section_id"] == 101
    assert [(o["knowledge_id"], o["position"]) for o in answer["objects"]] == [(10, 1), (32, 2), (34, 3)]
    shown = client.get("/api/game/graph/object?knowledge_id=34", headers=HEADERS).json()
    assert (shown["object"]["section_id"], shown["object"]["position"], shown["object"]["book_count"]) == (101, 3, 25)
    around = client.get("/api/game/graph/around?knowledge_id=11&before=2&after=0", headers=HEADERS).json()
    assert [o["knowledge_id"] for o in around["before"]] == [32, 34]


def test_a_pointer_on_a_type_neither_exercise_nor_advice_places_nothing_in_the_graph():
    g = placed_graph(False)
    g.obj(34, R, 121, "remark", 9034, order=34)
    place_book(g, {34: 10})
    assert g._book_order(R)[-2:] == [32, 34] and game_graph.resolve(g, knowledge_id=34)["section_id"] == 121
