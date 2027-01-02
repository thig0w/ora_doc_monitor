# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

`ora_doc_monitor` is a Python CLI tool that monitors and downloads Oracle documentation from two sources:
- **MOS (My Oracle Support):** Requires authenticated Playwright-driven Firefox automation with 2FA
- **Public Oracle docs:** No authentication, uses `requests` + BeautifulSoup to scrape and download PDFs

After downloading, it diffs old vs. new versions and copies changed files to a timestamped output folder.

## Package Manager

This project uses **UV**. Use `uv` for all dependency and environment operations:

```bash
uv sync          # Install dependencies
uv sync --dev    # Install including dev tools (ruff, pre-commit, poethepoet)
uv build         # Build the package
```

Common tasks are also available as **poe** shortcuts (requires `uv sync --dev`):

```bash
poe run          # Download all docs (auth + public) then diff
poe run-auth     # MOS authenticated docs only
poe run-noauth   # Public docs only
poe run-headed   # Run with browser window visible
poe test         # Run the test suite
poe check        # Lint + format-check (CI-style, no writes)
poe lint-fix     # Lint with auto-fix
poe format       # Format with ruff
poe pre-commit   # Run pre-commit hooks on all files
poe index        # Update the RAG index incrementally (installs the optional rag extra if needed)
poe migrate      # Migrate a v1.4.0 index to index schema v2 (installs the optional rag extra if needed)
poe index-status # Show the latest RAG indexing runs, read-only (optional rag extra)
poe sync         # Upgrade all deps (no cache) and reinstall Playwright Firefox
```

RAG is optional. `poe index` installs the `rag` extra on demand. A later `poe sync` or `uv sync` removes it; this is expected, and the next `poe index` reinstalls it.

## RAG Index

The RAG indexer lives in `source/rag_indexer.py` (CLI and full builds), `source/rag_incremental.py` (incremental updates), `source/rag_cache.py` (embedding cache), `source/rag_schema.py` (index schema v2 and migration) and `source/rag_status.py` (read-only run history). It is an optional extra: `poe index`, `poe migrate` and `poe index-status` use `uv run --extra rag`; `poe sync` must not install these dependencies.

- **Incremental by default:** `uv run poe index` compares SHA-256 file hashes and processes only new, changed and removed documents. If there is no index, it builds one. A run with no changes does not load the embedding model. When content changes, HNSW and FTS are dropped and rebuilt once at the end, because FTS does not see rows added later.
- **`uv run poe index --rebuild`:** Extracts all documents into `rag_index_building.duckdb` and replaces the index when done. It reuses and fills the embedding cache, but does not carry over previous `ingestion_runs` rows.
- **Migration:** `uv run poe migrate` upgrades a v1.4.0 index (index schema v1) in place to index schema v2 and seeds the cache from stored vectors, without recomputing embeddings; `uv run poe migrate --db <file>` selects another index file. The default command and `--rebuild` migrate a v1.4.0 index (index schema v1) automatically. Newer index schema versions are refused.
- **Embedding cache and resume:** Cache key is (`chunk_hash`, `model_name`, `dim`). Only unique cache misses are embedded, in batches of 256 (`EMBED_CHECKPOINT_BATCH`), each committed to `embedding_cache`. Documents are written one transaction at a time. On the next incremental run, stale `running` rows in `ingestion_runs` become `interrupted`, uncommitted documents are redone, and cached vectors are reused. A restart of `--rebuild` also reads cached vectors from a leftover building database.
- **`RAG_HASH_PRECHECK=1`:** Optional; incremental scans reuse the stored file hash when size and modification time are unchanged. Disabled by default, so every file is hashed.
- **Missing-folder safety:** Incremental runs keep the documents of a source folder that is missing or no longer configured. An existing folder with no PDFs causes its documents to be removed. A full rebuild includes only files currently on disk.
- **Tables:** `ingestion_runs` records each run's mode, status (`running`, `success`, `failed`, `interrupted`), document counters, `chunks_embedded` and `chunks_reused`, timings and errors. `index_meta` stores key/value metadata such as `schema_version`, model, dimension, extractor and `indexes_dirty`, which forces the next incremental run to rebuild the search indexes.
- **Summary:** Both modes end with the added/changed/removed/unchanged document counts, embedded/reused chunk counts and stage timings, printed to the console and written to `rag_index_timing.log`.

## Running the Application

```bash
poe run                  # Download all docs, then run diff
poe run-auth             # MOS authenticated docs only
poe run-noauth           # Public docs only
poe run-headed           # Show browser window (default: headless)
poe run --download       # Skip diff comparison after download
poe run --workers 4      # Parallel auth-doc workers (default: 2)
```

## Linting & Formatting

```bash
ruff check source/          # Lint
ruff check source/ --fix    # Lint with auto-fix
ruff format source/         # Format
```

Ruff config is in `pyproject.toml`: target Python 3.12, line length 88, double quotes, rules: E, F, UP, B, SIM, I.

## Required Environment Variables

```
MOSUSER=<Oracle Support username>      # or op://vault/item/field
MOSPASS=<Oracle Support password>      # or op://vault/item/field
MOSMFAKEY=<Base32-encoded TOTP key>   # or op://vault/item/field
LOG_LVL=<DEBUG|INFO|WARNING|ERROR>    # optional, default: ERROR
```

Values starting with `op://` are resolved at runtime via the `op` CLI (1Password). Requires the 1Password CLI to be installed and authenticated.

## Architecture

All source code lives in `source/`:

- **`cli.py`** — Click-based entry point. Spawns two threads (auth docs + public docs) in parallel. Each thread runs its own download then immediately triggers its own diff — auth and noauth diffs are fully decoupled and run as soon as their respective downloads finish. A `threading.Event` (`login_done`) gates the noauth thread until MOS login finishes, so the two flows do not fight for browser CPU during the SSO handshake.
- **`auth_extractor.py`** — Playwright/Firefox automation: logs into MOS with TOTP 2FA, then downloads PDFs in parallel workers. `download_docs()` immediately starts a `secrets-prefetch` daemon thread that calls `_resolve_secrets` and sets a `threading.Event` — this fires the 1Password prompt as early as possible, in parallel with Firefox launching. Worker-0 runs the MOS SSO + TOTP flow inside its own browser; `_login()` receives the pre-fetched credentials via the event/result dict (it does not call `_resolve_secrets` itself). Worker-0 publishes the resulting `storage_state` (cookies + localStorage) on a shared dict and keeps that same browser open to drain the queue — no dedicated bootstrap browser. Workers 1..N-1 launch their browser in parallel with the login, block on a `threading.Event` until `storage_state` is available, hydrate a context with it, and join the queue. All workers pull the next source off a shared `queue.Queue` until it is empty, so slow docs do not stall the others. `_collect_links()` returns `list[dict]` (keys: `href`, `data_href`, `meta_data`, `text`) via a single `page.evaluate` call to avoid races against Oracle JET re-renders. `execute_with_retry` retries on `NoValidLinksFound`.
- **`url_extractor.py`** — Downloads PDFs from public Oracle documentation pages by scraping HTML links with BeautifulSoup.
- **`diff_docs.py`** — Compares work vs. base folders by MD5 hash (not filename), copies diffs to `df_YYYYMMDDHHMM/`, and renders a Rich table (LEFT = new, RIGHT = removed). Renamed-but-unchanged files are ignored. Syncs base folder by removing/moving only changed files, then stores `000_checksumfile.md` in the base folder for the next run. Exposes `diff_auth_folders()` and `diff_noauth_folders()` as separate entry points.
- **`interface.py`** — Shared `logger` (loguru + Rich handler), `progressbar` (Rich Progress), and `console` (Rich Console) used across all modules.
- **`doc_sources.json`** — Configuration listing all documentation sources: `auth_req` (MOS doc IDs requiring login) and `noauth_req` (public URLs with folder names). "Xstore Supplemental Documentation Library" is in `noauth_req`.

### Download Output Structure

- `func_docs/` — MOS authenticated docs baseline (persistent); includes `000_checksumfile.md`
- `<name>_docs/` — Public doc baseline per source (persistent); includes `000_checksumfile.md`
- `func_docs_work/` / `<name>_work/` — Temporary download targets; deleted after sync
- `df_YYYYMMDDHHMM/` — Diff output: `*_new.*` and `*_old.*` pairs (only created when differences are detected)

### Key Design Patterns

- **Oracle JET detection:** Before reading anchors, `_wait_for_jet_ready` blocks on two JET-native readiness signals — `oj.Context.getPageContext().getBusyContext().isReady()` (JET's own busy context) and `oj-vb-content.oj-complete` (Virtual Builder subtree mounted). Both fire strictly after `networkidle`, so this is what prevents catching the DOM mid-render. Only then does `_collect_links` run a `page.wait_for_function` for anchor `href` population. Downloadable file links are identified by CSS selector `a[data-oce-meta-data], a[data-ucm-meta-data]` — two attribute types are used by MOS depending on the asset backend (OCM vs UCM).
- **Stale element avoidance:** After finding link elements, all attributes (`href`, `data-href`, `data-ucm-meta-data`/`data-oce-meta-data`, text) are extracted in a single `page.evaluate` call before Oracle JET can re-render the DOM. The download loop works with plain dicts. Two cases use click-based download via `page.expect_download`: (1) `javascript:` hrefs (Oracle JET session-authenticated downloads), where the download token is only issued through the JET click handler; (2) cross-domain plain HTTPS links (e.g. `fa-*.ocs.oraclecloud.com`), where `context.request.get()` only carries `support.oracle.com` cookies and gets bounced by the FA auth layer. Same-domain plain URLs use `context.request.get()` so browser session cookies carry over without opening a new tab. When clicking, the anchor is re-queried fresh by index immediately before `.click()` to avoid re-render races. The filename is taken from the `meta_data` JSON (`filename` field) when present, falling back to `download.suggested_filename` or URL path.
- **Firefox PDF auto-save:** Playwright's `firefox_user_prefs={"pdfjs.disabled": True}` forces PDFs to download instead of rendering inline.
- **Playwright thread-binding:** `sync_playwright()` handles are bound to the thread that created them, so every browser (each worker) is launched inside its own thread.
- **Shared session across workers:** Worker-0 runs the SSO flow in its own browser and writes the resulting `storage_state` (cookies + localStorage) to a shared dict. Once `login_done_internal` fires, workers 1..N-1 rehydrate a fresh context from that dict — avoiding the cost and risk of N parallel SSO flows, and avoiding a dedicated bootstrap browser that would close and be re-launched. Worker-0's own browser is reused straight into its download loop. Before returning, `_login` blocks until the account menu button (`#mc-id-sptemplate-account-menu-btn`) on the final MOS landing page (`https://support.oracle.com/support/`) is visible — the post-SSO redirect cascade is long and `networkidle` fires on any brief lull mid-cascade, so without this stronger signal the captured `storage_state` sometimes misses cookies that MOS plants late in the cascade and hydrating workers get bounced to `/signin/`. After the wait, an eager URL check (`/signin` or `login.oracle.com` still in the URL) returns `False` rather than exporting a half-authenticated snapshot.
- **Dynamic work dispatch:** Auth workers pull from a shared `queue.Queue` rather than a pre-partitioned slice, so a slow or failing doc on one worker does not leave the others idle.
- **Batched 1Password resolution:** `_resolve_secrets` takes a dict of env vars and resolves every `op://` ref in a single `op inject` subprocess call. The template is `.env`-style (`KEY={{ op://... }}` per line) and parsing splits on the first `=` so values containing `=` stay intact. Values must be single-line (fine for SSO creds and Base32 TOTP keys). Non-zero exits retry with linear backoff, stderr logged each time. Called from a `secrets-prefetch` daemon thread started at the top of `download_docs()` — before any worker thread or browser launches — so the 1Password prompt appears immediately. The `op://` refs are removed from `os.environ` (`os.environ.pop`) as soon as resolution succeeds. `_login()` then waits on the event and reads credentials from the shared result dict instead of touching the environment.
- **Test suite:** `pytest` under `tests/` — config in `pyproject.toml` (`testpaths = ["tests"]`, `pythonpath = ["source"]`). Run with `uv run pytest -q`.
