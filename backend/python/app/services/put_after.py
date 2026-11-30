"""Put-after placement (30 November 2026): an exercise the pipeline marks is read straight after the
object it names, usually the theorem or definition it practises, though the book prints it elsewhere.
A hint, an object of type `advice`, is placed the same way, usually straight after its exercise.

The pipeline (Kaicenat) may give an object of type `exercise` or `advice` `source_metadata.put_after`:
the `source_key` of another object of the same upload. Nothing stored is moved: `source_metadata.order`
and the object's section stay as printed, and the placement is worked out from them. This module holds
the one rule, shared with the game, which works it out again from the game's whole-book read
(docs/architecture/data.md). Below, "exercise" means an exercise or a hint:

1. A pointer is kept when its object is an exercise or a hint, the object named is in the book, it is
   not the object itself, and following the pointers from the object never comes back to it. Every
   other pointer is left out, and its object stays where it is printed.
2. The objects with no kept pointer keep their printed order.
3. Each exercise with a kept pointer is put straight after the object it names. Exercises naming the
   same object follow it in their printed order, each followed in the same way by the exercises that
   name it.
4. A placed exercise is in the section of the object it follows; through a chain, the section of the
   first object that is not itself placed. Every other object keeps its printed section.
5. Labels, the stored order and the stored section stay as printed.
6. Given its own answer again, the rule changes nothing.

`placement` is the rule over a book's objects in printed order. `check_upload` refuses an upload that
breaks the sender's four guarantees (Whole-book upload answers 422 and stores nothing). `refresh` keeps
what SQL sorts the agents' graph reads by: `knowledge.placed_order` and `knowledge.placed_section_id`
(migration 019), filled for every object of the book's whole-book read when the book holds a kept
pointer, and NULL otherwise.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Hashable, Mapping, Sequence

from psycopg2.extras import execute_values

EXERCISE = "exercise"
HINT = "advice"
# The types that may be placed, matched exactly: an exercise and a hint.
PLACEABLE = (EXERCISE, HINT)
KEY = "put_after"
# How many objects of a circle a refusal names before it only counts the rest.
CIRCLE_SHOWN = 12

# The printed order: book_read._OBJECTS', the whole-book read's and the Web Demo's list's. game_graph._ORDER
# puts knowledge.placed_order before it.
PRINTED_ORDER = """COALESCE((k.source_metadata->>'demo_order')::int, 2147483647),
         k.source_metadata->'order' NULLS LAST, k.knowledge_id"""

# The stored pointer as text, or null when there is none or it is not text: a read never fails on it.
POINTER_SQL = (f"CASE WHEN jsonb_typeof(k.source_metadata->'{KEY}') = 'string' "
               f"THEN k.source_metadata->>'{KEY}' END")


# --- the rule -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Placement:
    """The rule's answer for one book: `kept` maps each exercise or hint whose pointer is kept to the object
    it names; `order` gives every object once, as (id, section_id), in the order the reader meets them."""

    kept: dict[Hashable, Hashable]
    order: list[tuple[Hashable, Any]]


def placement(objects: Sequence[Mapping[str, Any]]) -> Placement:
    """The rule over a book's objects in printed order, each {id, type, section_id, put_after}: put_after
    the id of the object named, or None. Linear in the number of objects, whatever the chains."""
    ids = {item["id"] for item in objects}

    def pointer(item: Mapping[str, Any]) -> Hashable | None:
        """The pointer as rule 1 reads it before the circle test."""
        target = item.get(KEY)
        if target is None or item.get("type") not in PLACEABLE or target == item["id"] or target not in ids:
            return None
        return target

    following = {item["id"]: target for item in objects if (target := pointer(item)) is not None}
    # Following the pointers from an object comes back to it exactly when it is on a circle of them.
    circle: set[Hashable] = set()
    state: dict[Hashable, int] = {}  # 1 on the walk being made, 2 done
    for start in following:
        if start in state:
            continue
        walk: dict[Hashable, int] = {}
        at: Hashable | None = start
        while at is not None and at not in state:
            state[at] = 1
            walk[at] = len(walk)
            at = following.get(at)
        if at is not None and state[at] == 1:  # this walk closed a circle, from `at` on
            circle.update(list(walk)[walk[at]:])
        for item in walk:
            state[item] = 2
    kept = {item: target for item, target in following.items() if item not in circle}

    named: dict[Hashable, list[Hashable]] = {}
    for item in objects:
        if item["id"] in kept:
            named.setdefault(kept[item["id"]], []).append(item["id"])
    order: list[tuple[Hashable, Any]] = []
    for item in objects:
        if item["id"] in kept:
            continue
        section = item["section_id"]
        stack = [item["id"]]
        while stack:  # the object, then each placed object naming it, each with its own followers, in printed order
            at = stack.pop()
            order.append((at, section))
            stack.extend(reversed(named.get(at, ())))
    return Placement(kept=kept, order=order)


def resolve(rows: Sequence[Mapping[str, Any]], pointers: Mapping[Any, Any] | None = None) -> list[dict[str, Any]]:
    """A book's stored rows in printed order, {id, type, section_id, source_key}, as the rule's objects: each
    stored pointer, a source key (from the row's `put_after`, or `pointers` by id), turned into the id of the
    one object of the rows holding that key. A key no row holds, or two rows hold, names nothing."""
    holders: dict[str, list[Any]] = {}
    for row in rows:
        if row.get("source_key") is not None:
            holders.setdefault(str(row["source_key"]), []).append(row["id"])
    out = []
    for row in rows:
        key = pointers.get(row["id"]) if pointers is not None else row.get(KEY)
        found = holders.get(key, []) if isinstance(key, str) else []
        out.append({"id": row["id"], "type": row["type"], "section_id": row["section_id"],
                    KEY: found[0] if len(found) == 1 else None})
    return out


# --- the upload ---------------------------------------------------------------------------------------

@dataclass
class Refused(ValueError):
    """An upload that breaks one of the sender's guarantees, naming the object and the rule."""

    source_key: str
    rule: str
    message: str

    def __str__(self) -> str:
        return self.message

    def detail(self) -> dict[str, str]:
        """The 422's detail."""
        return {"code": "put_after_invalid", "source_key": self.source_key, "rule": self.rule,
                "message": self.message}


def check_upload(objects: Sequence[Any]) -> dict[str, str]:
    """The upload's pointers {placed object's source_key: named source_key}, once each has been checked.

    Raises Refused for the first object, in the upload's order, whose put_after is not a non-empty string
    (`not_text`), sits on an object whose type is neither `exercise` nor `advice` (`wrong_type`; 0.0.21
    called it `not_exercise` and refused a hint too), names its own object
    (`itself`), names no object of the upload (`unknown_object`) or a source key that several objects of the
    upload hold (`ambiguous_object`); then for the first whose pointers, followed, come back to it
    (`circle`). A put_after of null is no pointer. An object without a source key is left to the upload's
    own check, which refuses it. What a hint names is not checked: it may name any object, as an exercise
    may."""
    holders: dict[str, int] = {}
    for item in objects:
        if isinstance(item, dict):
            key = str(item.get("source_key") or "").strip()
            if key:
                holders[key] = holders.get(key, 0) + 1
    pointers: dict[str, str] = {}
    order: list[str] = []
    for item in objects:
        if not isinstance(item, dict) or not isinstance(item.get("source_metadata"), dict):
            continue
        value = item["source_metadata"].get(KEY)
        key = str(item.get("source_key") or "").strip()
        if value is None or not key:
            continue
        working_type = str(item.get("type") or "just a statement")
        if not isinstance(value, str) or not value:
            raise Refused(key, "not_text", f"Object {key!r}: source_metadata.put_after must be the source_key of "
                                           "another object of this upload, a non-empty string")
        if working_type not in PLACEABLE:
            raise Refused(key, "wrong_type", f"Object {key!r} is of type {working_type!r}; only an exercise or a "
                                             "hint (type advice) may carry source_metadata.put_after")
        if value == key:
            raise Refused(key, "itself", f"Object {key!r}: source_metadata.put_after names the object itself")
        if value not in holders:
            raise Refused(key, "unknown_object", f"Object {key!r}: source_metadata.put_after names {value!r}, "
                                                 "which is no object of this upload")
        if holders[value] > 1:
            raise Refused(key, "ambiguous_object", f"Object {key!r}: source_metadata.put_after names {value!r}, "
                                                   f"which {holders[value]} objects of this upload hold")
        pointers[key] = value
        order.append(key)
    # A key several objects hold is never named, so each walk below is one object's. Every key is walked once
    # (1 on the walk being made, 2 done), so the check is linear however long the chains are.
    state: dict[str, int] = {}
    circle: set[str] = set()
    for start in order:
        if start in state:
            continue
        walk: dict[str, int] = {}
        at = start
        while at in pointers and at not in state:
            state[at] = 1
            walk[at] = len(walk)
            at = pointers[at]
        if state.get(at) == 1:  # this walk met itself: a circle, from `at` on
            circle.update(list(walk)[walk[at]:])
        for key in walk:
            state[key] = 2
    for key in order:
        if key in circle:
            path, at = [key], pointers[key]
            while at != key:
                path.append(at)
                at = pointers[at]
            shown = [repr(step) for step in path[:CIRCLE_SHOWN]]
            if len(path) > CIRCLE_SHOWN:
                shown.append(f"... ({len(path)} objects in all)")
            raise Refused(key, "circle", f"Object {key!r}: following source_metadata.put_after comes back to it: "
                                         + " -> ".join(shown + [repr(key)]))
    return pointers


# --- what SQL sorts by --------------------------------------------------------------------------------

# The book's objects as its whole-book read holds them (book_read._OBJECTS: active, with a language-1 text),
# in printed order, with each stored pointer.
_BOOK = f"""
SELECT k.knowledge_id AS id, k.section_id, k.type, k.source_key, {POINTER_SQL} AS put_after
FROM knowledge k
JOIN section s ON s.section_id = k.section_id
JOIN language_knowledge lk ON lk.knowledge_id = k.knowledge_id AND lk.language_id = 1
WHERE s.grimoire_id = %s AND k.is_active
ORDER BY {PRINTED_ORDER}
"""

_SET = """
UPDATE knowledge AS k SET placed_order = v.placed_order, placed_section_id = v.placed_section_id
FROM (VALUES %s) AS v(knowledge_id, placed_order, placed_section_id)
WHERE k.knowledge_id = v.knowledge_id
  AND (k.placed_order IS DISTINCT FROM v.placed_order OR k.placed_section_id IS DISTINCT FROM v.placed_section_id)
"""

_CLEAR = """
UPDATE knowledge AS k SET placed_order = NULL, placed_section_id = NULL
FROM section s
WHERE s.section_id = k.section_id AND s.grimoire_id = %s
  AND (k.placed_order IS NOT NULL OR k.placed_section_id IS NOT NULL)
  AND NOT (k.knowledge_id = ANY(%s))
"""


def refresh(cur, grimoire_id: int, *, batch_size: int = 1000) -> int:
    """Store one book's placement for the agents' graph reads, inside the caller's transaction; return how
    many placements (kept pointers, a hint's included) the book holds.

    With at least one, every object of its whole-book read gets `placed_order` (its place, from 1) and a
    placed exercise or hint `placed_section_id` (its placed section); without one, the book's objects hold
    NULL in both. Any other object of the book is cleared. Only rows that change are written, so a book that
    never held a pointer is not written at all."""
    cur.execute(_BOOK, (grimoire_id,))
    rows = [dict(row) for row in cur.fetchall()]
    placed = placement(resolve(rows))
    filled: list[tuple[int, int, int | None]] = []
    if placed.kept:
        filled = [(int(knowledge_id), place, int(section) if knowledge_id in placed.kept else None)
                  for place, (knowledge_id, section) in enumerate(placed.order, 1)]
        execute_values(cur, _SET, filled, template="(%s::int, %s::int, %s::int)", page_size=batch_size)
    cur.execute(_CLEAR, (grimoire_id, [knowledge_id for knowledge_id, _, _ in filled]))
    return len(placed.kept)
