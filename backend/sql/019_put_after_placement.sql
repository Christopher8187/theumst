-- Theumst put-after placement (30 November 2026): an exercise the pipeline
-- marks with source_metadata.put_after is read straight after the object it
-- names. The agents' graph reads order a book's objects in SQL, so the
-- placement is kept beside the printed order, which stays as it is:
-- placed_order is an object's place in the placed order, from 1, for every
-- object of a book that holds a placement; placed_section_id is a placed
-- exercise's section. Both stay NULL in a book without placement, and
-- ingestion fills or clears them with the book's objects
-- (services/put_after.py).
-- Two nullable columns: changes no row and needs no backfill, since no stored
-- book holds put_after. Every statement can run again.

ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS placed_order int;
ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS placed_section_id int;
