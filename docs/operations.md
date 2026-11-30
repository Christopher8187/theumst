# Operations

Use this guide for LOCAL, COM and CN. Environment-specific domains, storage and permitted books stay in configuration and their owning documents. Preserve authorization already supplied by the task. The combined 0.0.7 task requests COM deployment after verified main publication; unrelated production changes require Christopher's authorization.

## Local setup and existing data

Use `.env.example` as the list of required settings and retain secrets only in the working environment. Install Docker and Compose, and use the root `compose.local.yml` for hot reload. The three frontends run on 5173, 5174 and 5175; FastAPI runs on 8000. The deployment-style internal proxy uses the configured loopback HTTP port.

Remote packaging uses `DB_PASSWORD_COM` or `DB_PASSWORD_CN` when supplied, falling back to `DB_PASSWORD` for existing configurations. The replacement COM database has its own generated password. Keep that private setting with the retained environment before future updates. Production containers restart unless explicitly stopped and retain at most three 10 MB log files each. The production Qdrant version is pinned to the tested 1.17.0 release.

An existing database must pass the reviewed readiness check before startup. A fresh disposable LOCAL database can be initialized by explicitly setting `SERVER=LOCAL` and `DB_SCHEMA_STARTUP_MODE=replay` for `initialize_database()`. Historical replay runs the baseline before numbered SQL and includes old seeds; never use it on production or an existing database merely to satisfy startup. Return to disabled replay for normal operation. A local release check should use its own Compose project, database, ports and volumes.

Use `docker compose --env-file .env -f compose.local.yml ps` to inspect and `up --build -d` for the configured existing local stack. `down` stops containers while preserving named volumes. Volume deletion is a separate destructive operation requiring explicit scope. [Testing](testing.md) explains disposable verification.

## Fresh COM provisioning

The COM target is theumst-lon1 at 209.97.130.228 in DigitalOcean's LON1 region. It replaced the New York droplet at 167.71.20.50 on 1 November 2026. That droplet and the earlier 165.227.23.136 are destroyed. The Parent Repo `docs/theumst-droplet-deployment-handoff.md` records the verified SSH key/host, DNS, storage and resources. Normal application root remains `/var/www/theumst.com`. Bootstrap through root, then verify the retained `chris` deployment account and sudo access.

Christopher selected a fresh database on 10 September 2026. Preserve recovered Spaces objects; they do not restore PostgreSQL or Qdrant. Install Docker Engine/Compose using the official Ubuntu repository, Nginx and Certbot. Allow 22/80/443, keep the internal proxy loopback-only, and expose no database/vector port publicly. The small server uses swap; record actual memory, disk and response behavior before declaring capacity sufficient.

Use the tracked `compose.deploy.yml` (or its matching example when provisioning another checkout) with private environment settings. The example mounts only `backend/sql/schema.sql` for first PostgreSQL initialization; it does not replay historical seeds. Start the database and Qdrant dependencies, validate readiness, take a custom-format dump of that initialized state, restore it into a disposable verification database, and verify its SHA-256. This provides a fresh-install recovery baseline without claiming recovery of old user data. The backend's `FORWARDED_ALLOW_IPS` trusts Docker's private ranges, so it sees clients' addresses through both proxies; the game's sign-in and the website's login limit wrong passwords by them.

Deploy the exact published source and recorded build artifacts. First startup must include dependencies; the established-server `--no-deps` update command is insufficient. Configure the host proxy after issuing the `theumst-com` certificate for both hostnames. Follow [certificate renewal](certificate-renewal.md), then check health, access, static assets, restart behavior, resource use and backup retention. Record any bootstrap-specific command and the source/artifact identity in release evidence.

## Backup and release update

Inspect the selected server read-only before deployment. Record its source revision, running services, database names, migration state, storage mode and existing previous release. Preserve the remote environment and deployment configuration. Verify that local target configuration matches those retained settings before uploading; the current packager builds its target environment from local settings.

Create a PostgreSQL custom-format dump and restore it into a disposable verification database. Check required tables, representative row counts and the migration state after restoration. Save and independently verify its SHA-256. Retain secure copies of the current source/configuration and the corresponding Qdrant/storage recovery information. Keep backups outside public release assets. Record backup identity, date, verification commands and result. A syntactically valid digest alone does not establish a usable backup.

After [release verification and publication](releases.md), run `dev/sh/agent_deploy.sh COM <verified-backup-sha256>` from the exact published source. The Windows wrapper accepts the corresponding argument. Run the script itself from Git Bash with `THEUMST_SSH_KEY_DIR` set to the Windows key folder, as the wrapper sets it ([RUN.md](../dev/RUN.md)). The task selects the environment; do not deploy CN as part of COM work.

The script transfers one compressed archive, retains the previous remote source tree, applies only missing reviewed migrations using the new image, starts backend/demo without recreating database/vector dependencies, then recreates the internal proxy so it resolves the current backend address. Since 0.0.18, once the backend answers, it builds the whole-book reads and checks them ([below](#whole-book-reads)), and stops if a book failed or is still stale. It does not fill the [word index](#word-index) or snapshot Qdrant. Read current `_common.sh` before relying on this sequence. A retained `.previous` tree blocks another update and must be resolved deliberately after verification.

Record the deployment artifact SHA-256 and source revision. Check root page, `/health`, `/health/db`, `/health/qdrant`, `/health/assets` and `/health/storage`, the protected demo access path and representative authenticated reading. Match the deployed revision to the annotated release tag. A static homepage check does not establish study persistence or visibility.

## Whole-book reads

Since 0.0.15 every book has a stored whole-book read, which ingestion rebuilds ([data architecture](architecture/data.md)). Since 0.0.16 it has two rows, `book_read` for the Web Demo and `book_game_read` for the game, and the command builds and checks both. Since 0.0.18 the deploy runs the command and then `--check` itself, once the new backend answers, so a release that changes the answer, as 0.0.17's `source_label` did, never goes on serving the answers stored before it: each changed book gets a new version, which the game and the Web Demo download once. Build them by hand after restoring PostgreSQL and after changing book facts with SQL. From the published source run `dev/sh/agent_build_book_reads.sh COM`, which runs the command in the backend container over SSH. On the server it is:

```
cd /var/www/theumst.com && sudo docker compose --env-file .env -f compose.deploy.yml exec -T backend \
    python -m scripts.build_book_reads [--book ID ...] [--check]
```

Without `--book` it covers every grimoire in id order, hidden ones included. Each book has its own transaction, so one failure leaves the others written, and a second run changes nothing. It prints `book_read format 1; book_game_read format 1`, a line per book for each row, and a last line with each row's totals, the gzip bytes in all and the seconds. A line starts `book <id>` and the row's name. A `book_read` line gives the book's objects, sections, relations by type and shared crystals, and a `book_game_read` line its objects, figure links and page scans. Both then give raw and gzip bytes, the version's first 12 hex characters, `written`, `unchanged` or `failed`, and the seconds the row took. Each row's build has its own savepoint, so one row can fail while the other is written. A failed line gives the error on that line, its whitespace collapsed and cut to 200 characters, and deletes that stored row, as a failed upload does; the backend's warning log says the same for uploads and submissions. Since put-after placement (30 November 2026, unreleased) a run without `--check` first stores each book's placement for the game agents' graph reads (`knowledge.placed_order` and `placed_section_id`), writing only rows that change, and prints nothing more for it; `--check` does not check it. `--check` writes nothing and says `current`, `stale` or `missing` instead. It exits 0 when all is well, 1 when a row failed, and 2 when `--check` found a stale or missing row. Until it has run, the Web Demo's route and the game's book answer 409, and clients fall back to what they keep or read per object.

## Word index

Since 0.0.19 the game agents' [search](game-agents.md#search) ranks by words in the Qdrant collection `knowledge-words-bm25`, one point per active object of every book, hidden books included ([data architecture](architecture/data.md)). The deploy does not fill it. Since 0.0.20 an upload writes its own book's words once its objects are committed, and deletes the words of the objects it turned off, and a submission writes its object's words (`services/word_index_fill.py`). The upload's answer says how under `word_index`: `{"state": "written", "written", "stale_deleted"}`, `{"state": "off"}` with Qdrant off, or `{"state": "failed", "error"}`, when the upload is kept and the backend's warning log says the same. Fill it by hand after the release that adds it, after a Qdrant snapshot of the books' vectors ([below](#qdrant-snapshot)), after restoring Qdrant or PostgreSQL, and for a book whose upload answered `failed`. On the server:

```
cd /var/www/theumst.com && sudo docker compose --env-file .env -f compose.deploy.yml exec -T backend \
    python -m scripts.fill_word_index [--book ID ...] [--check]
```

Without `--book` it covers every grimoire. It creates the collection with its sparse vector `words` (Qdrant's `idf` modifier, kept on disk) and its payload indexes (`knowledge_id` and `grimoire_id` integer, `name_key` keyword) when they are missing, writes each object's point 1,000 objects at a time, so memory stays flat, and deletes the points of objects no longer active. It reads PostgreSQL and never writes it, and it never touches another collection. A second run changes nothing. It prints `<collection>: created` or `present`, a line every 10,000 objects, and a last line: `<objects> objects in <books> books; <n> written; <n> stale deleted; <t> terms an object on average (AVGDL 18.0); <s> s`. `--check` writes nothing and prints `<n> missing` and `<n> stale found` instead, or `knowledge-words-bm25: missing` when there is no collection. It exits 0 when all is well, 1 when something failed, and 2 when `--check` found a missing or stale point or no collection. `word_index.AVGDL` is a fixed 18, the average of a sample of COM's books, so no point is rewritten when books arrive; if the printed average drifts far from it, change the constant in a release and run the command again.

Until it has run, the search answers by meaning only and says `"words": "off"`, or 503 `search_unavailable` when search by meaning is off too. Before 0.0.20 a book uploaded after the run was found by meaning only until `--book <id>` ran for it, and a re-uploaded book kept its old words; the search leaves out any hit whose object is no longer active.

Search by meaning needs `EMBEDDING_API_URL`, `EMBEDDING_API_KEY` and `EMBEDDING_MODEL` in the server's `.env`, which the packager copies from the local `.env` ([security](security.md)). To check the provider against the books' stored vectors, search with the game's key for stored objects by their own name and statement: each must come back with `scores.meaning` of 0.99 or more, which is the cosine of the route's query vector and the object's stored vector. The route puts the pipeline's instruction line first, without which the cosine falls to about 0.93 ([game agents' reads](game-agents.md#search)).

### Qdrant snapshot

Take a snapshot of a Qdrant collection before the first change to the vector store, such as the word index's first fill. The snapshot is written inside the Qdrant container, outside its volume, so copy it out and remove it there. For the books' vectors:

```
cd /var/www/theumst.com && sudo docker compose --env-file .env -f compose.deploy.yml exec -T backend python -c \
    "from app.services.qdrant import qdrant_service as q; print(q._request('POST', '/collections/knowledge-qwen3-embedding-4b/snapshots', params={'wait': 'true'}, timeout=1800))"
sudo docker compose --env-file .env -f compose.deploy.yml cp \
    qdrant:/qdrant/snapshots/knowledge-qwen3-embedding-4b/<name> /var/backups/theumst/<release folder>/
```

The answer names the snapshot, its size and its SHA-256 `checksum`; compare `sha256sum` of the copy with it before deleting the container's copy with `DELETE /collections/knowledge-qwen3-embedding-4b/snapshots/<name>`. `PUT /collections/<collection>/snapshots/recover` with `{"location": "file:///qdrant/snapshots/<collection>/<name>"}`, after copying the file back in, restores the collection. Record the collections and their point counts (`POST /collections/<collection>/points/count` with `{"exact": true}`) before and after the change.

## Recovery and troubleshooting

When an old website remains visible after deployment, compare `RELEASE_REVISION`, HTML asset references and `Cache-Control` from both HTTPS hostnames before attributing it to caching or DNS. Public and dashboard HTML must revalidate as described in [backend architecture](architecture/backend.md); [frontend architecture](architecture/frontend.md#desktop-navigation-and-entry-urls) owns the visible root URL. A current server response does not establish which build an open tab is running. Inspect that tab, then reload while bypassing cache with Ctrl+Shift+R when needed. Record unavailable browser observations instead of claiming the cause was reproduced. Changing window URLs is not a cache fix.

On failed application startup, retain logs and both source trees. Inspect Compose status, backend schema errors, internal-proxy upstream resolution and dependency health. Restore the previous application tree only after confirming its compatibility with the current schema. Restore PostgreSQL from the verified backup only when a live-data rollback is explicitly authorized; restoring source alone does not undo SQL changes.

SSH connection timeout means remote state was not inspected. A missing Docker engine is a local runtime problem; simulated service tests cannot replace database checks. [Certificate renewal](certificate-renewal.md) owns COM/CN renewal differences. [Backend RUN](../backend/RUN.md) and [dev RUN](../dev/RUN.md) retain useful current operating findings.
