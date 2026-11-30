"""UMST's agents' graph reads (0.0.19), for the game's key.

The agents' tools (the door, on the reader's PC) ask theumst.com about any book here: an object with
its load, a crystal's members across books, what an object uses and what uses it, closures over
crystals, a section in book order and the objects around one, the source's pages, and objects matched
by their source key. Nothing about books is kept on the PC, and nothing sent here is stored.

Every route takes the game's key, as every /api/game call does, and needs Web Demo access. Each call
counts once as the `graph` kind of the key's per-minute allowance, the tier's number, as `book` and
`character` do. Only active objects of the books the Web Demo shows are read, inside each query
(services/game_graph.py). Errors are /api/game's {"code", "detail"}. docs/game-agents.md gives the
shapes.

Since 0.0.20 the object, crystal, uses, used-by and closure routes take parameters 0.0.19 does not know:
max_chars and page on all five, objects and leave_out on the closure, reader_grimoire_id on the crystal
route. They act only with paged=true. Without it the request is answered as the same request with them
taken out (_SizedRoute), so a door built for 0.0.19, which already sends them, gets 0.0.19's answers.
"""
from __future__ import annotations

from typing import Annotated, Any, Callable, Coroutine, Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ..database import transaction
from ..dependencies import DEMO_ACCESS_POINT
from ..services import game_graph
from ..services.game_graph import SqlGraph
from .game import GameError, _install_id, _invalid, _key, _no_store

GRAPH_KIND = "graph"
SOURCE_KEY_MAX_CHARACTERS = 200
_BOOL = TypeAdapter(bool)


def _paged_on(request: Request) -> bool:
    """Whether the request says paged=true as FastAPI reads the `paged` parameter: its last value, and true for
    pydantic's words for true (true, 1, yes, on, t, y, in any case). A value FastAPI refuses is not true here,
    and FastAPI then answers it 422 as before."""
    value = request.query_params.get("paged")
    if value is None:
        return False
    try:
        return _BOOL.validate_python(value)
    except ValidationError:
        return False


def _taken_out(query_string: bytes, names: frozenset[str]) -> bytes:
    """query_string less every parameter named in names, each piece's name read as Starlette reads it
    (parse_qsl of its Latin-1 text); every other piece is kept byte for byte and in its place."""
    return b"&".join(piece for piece in query_string.split(b"&")
                     if not any(name in names for name, _ in parse_qsl(piece.decode("latin-1"),
                                                                       keep_blank_values=True)))


def _adds(*names: str):
    """Marks a sized route with the parameters 0.0.20 adds to it, which _SizedRoute takes out without paged=true."""
    def mark(endpoint):
        endpoint.added_in_0_0_20 = frozenset(names)
        return endpoint
    return mark


class _SizedRoute(APIRoute):
    """0.0.20 (the second independent read, 29 November): on a route marked with _adds, a request without
    paged=true is answered as the same request without the parameters 0.0.20 adds, before FastAPI reads any of
    them. Its status and body are then the answer to that request to the character: no page, no cap, no walk
    from several objects, no branch left out, no 422 for their values, as 0.0.19 ignores parameters it does not
    know. With paged=true the request goes through whole."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        names = getattr(self.endpoint, "added_in_0_0_20", None)
        if not names:
            return handler

        async def sized(request: Request) -> Response:
            if not _paged_on(request):
                scope = dict(request.scope)
                scope["query_string"] = _taken_out(request.scope.get("query_string", b""), names)
                request = Request(scope, request.receive)
            return await handler(request)

        return sized


router = APIRouter(
    prefix="/api/game/graph", tags=["game"], dependencies=[Depends(_no_store), Depends(_install_id)],
    route_class=_SizedRoute,
)

KnowledgeId = Annotated[int | None, Query(ge=1, le=2_147_483_647)]
SourceKey = Annotated[str | None, Query(min_length=1, max_length=SOURCE_KEY_MAX_CHARACTERS)]
BookId = Annotated[int | None, Query(ge=1, le=2_147_483_647)]
# 0.0.20: an answer's size as the door hands it on, and which page of a long answer. They act only with
# paged=true. Without it _SizedRoute takes them out, whatever they hold, as 0.0.19 ignores parameters it does not
# know: a door built before 0.0.20 already sends them, and must keep 0.0.19's answers (the independent read of 29
# November). They are read as text and checked by _sized.
Paged = Annotated[bool, Query()]
MaxChars = Annotated[str | None, Query()]
Page = Annotated[str | None, Query()]
# 0.0.20: ids sent as repeated parameters (objects=1&objects=2), as one list with commas (objects=1,2), or both.
IdList = Annotated[list[str] | None, Query(max_length=game_graph.STARTS_MOST)]
_INT_MAX = 2_147_483_647


def _whole(text: str, least: int, most: int) -> int | None:
    """text as a whole number from least to most, or None. Only ASCII digits, at most ten of them: str.isdigit()
    also takes "²" and other digits int() refuses, and a long run of digits int() refuses too."""
    if not (text.isascii() and text.isdigit() and len(text) <= 10):
        return None
    number = int(text)
    return number if least <= number <= most else None


def _sized(paged: bool, max_chars: str | None, page: str | None) -> tuple[int | None, int | None]:
    """max_chars and page as the reads take them: (None, None) without paged, else each checked, 422 naming it."""
    if not paged:
        return None, None
    out: list[int | None] = []
    for name, text, least, most in (("max_chars", max_chars, game_graph.CHARS_LEAST, game_graph.CHARS_MOST),
                                    ("page", page, 1, game_graph.PAGE_MOST)):
        number = None if text is None else _whole(text, least, most)
        if text is not None and number is None:
            raise _invalid(f"{name} is a whole number from {least} to {most}", f"query.{name}")
        out.append(number)
    return out[0], out[1]


def _ids(values: list[str] | None, field: str, most: int) -> list[int] | None:
    """The ids of a list parameter, in order, each once; 422 for anything else."""
    if values is None:
        return None
    out: list[int] = []
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            number = _whole(part, 1, _INT_MAX)
            if number is None:
                raise _invalid(f"{field} holds ids from 1 to {_INT_MAX}", field)
            if number not in out:
                out.append(number)
    if len(out) > most:
        raise _invalid(f"{field} holds at most {most} ids", field)
    return out


class MatchItem(BaseModel):
    source_key: str = Field(min_length=1, max_length=SOURCE_KEY_MAX_CHARACTERS)
    grimoire_id: int | None = Field(default=None, ge=1, le=2_147_483_647)


class MatchBody(BaseModel):
    objects: list[MatchItem] = Field(min_length=1, max_length=game_graph.MATCH_MOST)


def _reader(request: Request) -> dict[str, Any]:
    """The key, counted once as a `graph` request; it needs Web Demo access."""
    return _key(request, kind=GRAPH_KIND, access_point=DEMO_ACCESS_POINT)


def _named(knowledge_id: int | None, source_key: str | None) -> None:
    if (knowledge_id is None) == (source_key is None):
        raise _invalid("Send exactly one of knowledge_id and source_key", "knowledge_id")


def _object(source: SqlGraph, knowledge_id: int | None, source_key: str | None,
            grimoire_id: int | None) -> dict[str, Any]:
    try:
        return game_graph.resolve(source, knowledge_id=knowledge_id, source_key=source_key, grimoire_id=grimoire_id)
    except game_graph.NotFound as exc:
        raise GameError(404, "not_found", str(exc)) from None
    except game_graph.Ambiguous as exc:
        raise GameError(409, "ambiguous", str(exc)) from None


def _answer(read, *args, **kwargs) -> dict[str, Any]:
    try:
        return read(*args, **kwargs)
    except game_graph.NotFound as exc:
        raise GameError(404, "not_found", str(exc)) from None
    except game_graph.TooSmall as exc:
        raise _invalid(str(exc), "max_chars") from None


@router.get("/object")
@_adds("max_chars", "page")
def get_object(request: Request, knowledge_id: KnowledgeId = None, source_key: SourceKey = None,
               grimoire_id: BookId = None, max_chars: MaxChars = None, page: Page = None, paged: Paged = False):
    """One object in full with its support component in full and what the component uses (history A4).
    With paged=true and max_chars or page (0.0.20) the whole component, a page at a time. Since 0.0.20 the
    object names its figures, whose urls POST /api/game/grimoires/{id}/figures sends; in pages, on page 1 only."""
    max_chars, page = _sized(paged, max_chars, page)
    _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        obj = _object(source, knowledge_id, source_key, grimoire_id)
        return _answer(game_graph.load, source, obj, max_chars=max_chars, page=page)


@router.get("/crystal")
@_adds("max_chars", "page", "reader_grimoire_id")
def get_crystal(request: Request, crystal_id: KnowledgeId = None, knowledge_id: KnowledgeId = None,
                source_key: SourceKey = None, grimoire_id: BookId = None, reader_grimoire_id: BookId = None,
                max_chars: MaxChars = None, page: Page = None, paged: Paged = False):
    """A crystal's members in every visible book, by the crystal's id or one of its members. With paged=true,
    reader_grimoire_id (0.0.20) puts the reader's book's members right after the preferred one."""
    max_chars, page = _sized(paged, max_chars, page)
    if crystal_id is not None and (knowledge_id is not None or source_key is not None):
        raise _invalid("Send crystal_id, or one of knowledge_id and source_key", "crystal_id")
    if crystal_id is None:
        _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        if crystal_id is None:
            crystal_id = int(_object(source, knowledge_id, source_key, grimoire_id)["crystal_id"])
        return _answer(game_graph.crystal, source, crystal_id, reader_grimoire_id=reader_grimoire_id,
                       max_chars=max_chars, page=page)


def _arrows(request: Request, direction: str, knowledge_id, source_key, grimoire_id, max_chars, page, paged):
    max_chars, page = _sized(paged, max_chars, page)
    _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        obj = _object(source, knowledge_id, source_key, grimoire_id)
        return _answer(game_graph.arrows, source, obj, direction, max_chars=max_chars, page=page)


@router.get("/uses")
@_adds("max_chars", "page")
def get_uses(request: Request, knowledge_id: KnowledgeId = None, source_key: SourceKey = None,
             grimoire_id: BookId = None, max_chars: MaxChars = None, page: Page = None, paged: Paged = False):
    """What the object uses directly, in book order."""
    return _arrows(request, "uses", knowledge_id, source_key, grimoire_id, max_chars, page, paged)


@router.get("/used-by")
@_adds("max_chars", "page")
def get_used_by(request: Request, knowledge_id: KnowledgeId = None, source_key: SourceKey = None,
                grimoire_id: BookId = None, max_chars: MaxChars = None, page: Page = None, paged: Paged = False):
    """What uses the object directly, in book order."""
    return _arrows(request, "used_by", knowledge_id, source_key, grimoire_id, max_chars, page, paged)


@router.get("/closure")
@_adds("max_chars", "page", "objects", "leave_out")
def get_closure(
    request: Request,
    knowledge_id: KnowledgeId = None,
    source_key: SourceKey = None,
    grimoire_id: BookId = None,
    direction: Literal["down", "up"] = "down",
    reader_grimoire_id: BookId = None,
    words: Annotated[int, Query(ge=game_graph.WORDS_LEAST, le=game_graph.WORDS_MOST)] = game_graph.WORDS_DEFAULT,
    max_chars: MaxChars = None,
    page: Page = None,
    objects: IdList = None,
    leave_out: Annotated[list[str] | None, Query(max_length=game_graph.LEAVE_OUT_MOST)] = None,
    paged: Paged = False,
):
    """The closure over crystals, down or up, across books, nearest first inside a budget of words. With
    paged=true and objects (0.0.20), one walk from several objects; with leave_out, crystals of cancelled
    branches are not entered. Without paged=true objects, leave_out, max_chars and page are taken out."""
    max_chars, page = _sized(paged, max_chars, page)
    starts = _ids(objects, "objects", game_graph.STARTS_MOST)
    cancelled = _ids(leave_out, "leave_out", game_graph.LEAVE_OUT_MOST) or []
    if starts is not None:
        if knowledge_id is not None or source_key is not None:
            raise _invalid("Send objects, or one of knowledge_id and source_key", "objects")
        if not starts:
            raise _invalid("objects names at least one object", "objects")
    else:
        _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        if starts is None:
            first = _object(source, knowledge_id, source_key, grimoire_id)
            rows = None
        else:
            found = source.objects(starts)
            missing = [knowledge_id for knowledge_id in starts if knowledge_id not in found]
            if missing:
                raise GameError(404, "not_found", "No such knowledge object in a book the reader may see: "
                                + ", ".join(str(knowledge_id) for knowledge_id in missing))
            rows = [found[knowledge_id] for knowledge_id in starts]
            first = rows[0]
        return _answer(game_graph.closure, source, first, direction=direction,
                       reader_grimoire_id=reader_grimoire_id, budget=words, max_chars=max_chars, page=page,
                       starts=rows, leave_out=cancelled)


@router.get("/section")
def get_section(request: Request, section_id: KnowledgeId = None, knowledge_id: KnowledgeId = None,
                source_key: SourceKey = None, grimoire_id: BookId = None):
    """A section's own objects in book order, by the section's id or one of its objects."""
    if section_id is not None and (knowledge_id is not None or source_key is not None):
        raise _invalid("Send section_id, or one of knowledge_id and source_key", "section_id")
    if section_id is None:
        _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        if section_id is None:
            section_id = int(_object(source, knowledge_id, source_key, grimoire_id)["section_id"])
        return _answer(game_graph.section, source, section_id)


@router.get("/around")
def get_around(
    request: Request,
    knowledge_id: KnowledgeId = None,
    source_key: SourceKey = None,
    grimoire_id: BookId = None,
    before: Annotated[int, Query(ge=0, le=game_graph.AROUND_MOST)] = 5,
    after: Annotated[int, Query(ge=0, le=game_graph.AROUND_MOST)] = 5,
):
    """The objects just before and after one in its book's reader order."""
    _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        obj = _object(source, knowledge_id, source_key, grimoire_id)
        return _answer(game_graph.around, source, obj, before, after)


@router.get("/pages")
def get_pages(request: Request, knowledge_id: KnowledgeId = None, source_key: SourceKey = None,
              grimoire_id: BookId = None):
    """The scans of the pages the object appeared on."""
    _named(knowledge_id, source_key)
    _reader(request)
    with transaction() as (_, cur):
        source = SqlGraph(cur)
        obj = _object(source, knowledge_id, source_key, grimoire_id)
        return _answer(game_graph.pages, source, obj)


@router.post("/match")
def post_match(body: MatchBody, request: Request):
    """Objects named by source key, with an optional book each, matched to their ids in one request."""
    _reader(request)
    with transaction() as (_, cur):
        return game_graph.match(SqlGraph(cur), [item.model_dump() for item in body.objects])
