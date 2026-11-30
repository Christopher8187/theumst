"""Migration 019 (put-after placement) and schema.sql add the same two columns to knowledge.

These checks read the SQL text; they do not run it. test_put_after_postgres.py runs the migration on a
database as 0.0.20 left it.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from app import reviewed_migrations

ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = ROOT / "backend/sql/019_put_after_placement.sql"
MIGRATION = MIGRATION_PATH.read_text(encoding="utf-8")
SCHEMA = (ROOT / "backend/sql/schema.sql").read_text(encoding="utf-8")
PLACEMENT = next(
    migration for migration in reviewed_migrations.REVIEWED_MIGRATIONS if migration.key == "put_after_placement_v1"
)
COLUMNS = [
    "ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS placed_order int;",
    "ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS placed_section_id int;",
]


def statements(sql: str) -> list[str]:
    """The file's statements, comments dropped and whitespace collapsed."""
    text = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    return [" ".join(part.split()) + ";" for part in text.split(";") if part.strip()]


def test_the_migration_adds_two_nullable_columns_and_changes_no_row():
    assert statements(MIGRATION) == COLUMNS
    for statement in statements(MIGRATION):
        assert "NOT NULL" not in statement and "DEFAULT" not in statement  # no stored row is rewritten or filled
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|INDEX)\b", statement), statement
    assert "%" not in MIGRATION


def test_the_fresh_schema_makes_the_same_columns_after_knowledge_is_made():
    fresh = statements(SCHEMA)
    for statement in COLUMNS:
        assert statement in fresh
    made = SCHEMA.index("CREATE TABLE IF NOT EXISTS knowledge (")
    assert all(SCHEMA.index(statement) > made for statement in COLUMNS)


def test_019_is_pinned_last_after_018_with_its_columns_as_the_markers():
    data = MIGRATION_PATH.read_bytes()
    assert b"\r" not in data  # .gitattributes keeps *.sql at LF on every machine
    assert hashlib.sha256(data).hexdigest() == PLACEMENT.sha256
    migrations = reviewed_migrations.REVIEWED_MIGRATIONS
    assert migrations[-1] is PLACEMENT and migrations[-2].key == "game_agent_reads_v1"
    assert PLACEMENT.filename == "019_put_after_placement.sql"
    assert [(marker.kind, marker.name) for marker in PLACEMENT.exclusive_markers] == [
        ("column", "public.knowledge.placed_order"),
        ("column", "public.knowledge.placed_section_id"),
    ]
    assert not PLACEMENT.shared_markers
