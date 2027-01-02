# ora_doc_monitor

A CLI tool for monitoring Oracle Retail documentation updates. It downloads PDFs from MOS (My Oracle Support) and public Oracle documentation pages, then generates a diff report highlighting what changed between runs.

## Setup

**Requirements:** Python >= 3.11 and [UV](https://github.com/astral-sh/uv). Firefox is installed automatically by Playwright — no system Firefox or `geckodriver` needed.

```bash
uv sync
uv run playwright install firefox
```

On macOS 27, the system can block Playwright Firefox from accessing the default
Firefox application data directory. The launcher then fails with
`Could not find profile folder`. On macOS, this tool automatically gives each
Firefox browser an isolated temporary application data directory and removes it
when the browser closes. No additional macOS permissions are required.

Create a `.env` file in the project root — `python-dotenv` loads it automatically:

```env
MOSUSER=<your Oracle Support username>
MOSPASS=<your Oracle Support password>
MOSMFAKEY=<Base32-encoded TOTP secret key>
LOG_LVL=ERROR   # optional: DEBUG | INFO | WARNING | ERROR
```

`MOSMFAKEY` is the Base32 secret from your MOS two-factor authentication setup (the key used to generate TOTP codes).

**1Password integration:** Any of the three secrets can be a 1Password reference instead of a plain value. If the value starts with `op://`, it is resolved at runtime via the `op` CLI:

```env
MOSUSER=op://vault/item/username
MOSPASS=op://vault/item/password
MOSMFAKEY=op://vault/item/totp-secret
```

Requires the [1Password CLI](https://developer.1password.com/docs/cli/) (`op`) to be installed and authenticated.

## Usage

```bash
# Download all sources and run diff
python -m source.cli

# Download MOS (authenticated) docs only
python -m source.cli --auth_docs

# Download public docs only
python -m source.cli --no_auth_docs

# Show the Firefox browser window instead of running headless
python -m source.cli --headed

# Download only, skip the diff step
python -m source.cli --download

# Tune parallel auth-doc workers (default: 2, shares a single login session)
python -m source.cli --workers 4
```

## RAG Index

RAG is optional. The following command installs the `rag` extra on demand
and updates the vector index. By default the update is incremental: only new,
changed and removed documents are processed.

```bash
uv run poe index

# Show the latest indexing runs (read-only)
uv run poe index-status
uv run poe index-status --limit 20 --db rag_index.duckdb
```

A later `uv run poe sync` or `uv sync` removes these optional dependencies,
which is expected. The next `uv run poe index` reinstalls them automatically.

### Incremental Updates

Each incremental run compares the SHA-256 of every PDF with the hash stored in
the index:

- A new PDF is added, a changed PDF replaces its previous chunks, and a PDF
  that was deleted from disk is removed from the index.
- A renamed PDF is treated as a removal plus a new document.
- If no index exists, the default command builds one.
- If nothing changed, the run does not load the embedding model and does not
  rebuild the search indexes.
- When the content changes, the HNSW and full-text indexes are rebuilt once at
  the end of the run.

By default the SHA-256 of every PDF is computed for change detection. Set
`RAG_HASH_PRECHECK=1` to reuse the stored SHA-256 when a PDF's size and
modification time are both unchanged. This is an optional optimization; leave
it off to detect any content change, including one that preserves size and
modification time.

If a source folder is missing entirely, an incremental run logs a warning and
keeps that folder's documents in the index. The same applies to folders that
are no longer configured. If a folder exists but contains no PDFs, its
documents are removed, because the folder is considered present.

### Full Rebuild

```bash
uv run poe index --rebuild
```

`--rebuild` extracts every document again into `rag_index_building.duckdb`
and replaces `rag_index.duckdb` only after the new index is complete. It reuses
cached embeddings and computes only the missing ones. A full rebuild contains
only the documents currently on disk, so documents from a missing source folder
are not kept. It also starts a new run history; only the embedding cache is
copied from the previous index.

### Migration from an index built by app v1.4.0

An index built by app v1.4.0 (index schema v1) is upgraded to index schema v2 in place,
without recomputing embeddings. Both the default incremental command and
`--rebuild` migrate a v1.4.0 index (index schema v1) automatically first. To migrate without
updating the content:

```bash
uv run poe index --migrate
uv run poe index --migrate --db path/to/rag_index.duckdb
```

Migration seeds the embedding cache with the existing vectors and compacts the
database file. Running `--migrate` on a current index does nothing. An index
using a newer index schema version is refused.

### Embedding Cache and Resume

Embeddings are cached in `embedding_cache`, keyed by the SHA-256 of the chunk
text, the embedding model and the vector dimension. Before embedding, the
indexer looks up each chunk and embeds only the unique texts that are missing.
If a changed document keeps some of its text, those chunks reuse their vectors.
The cache is kept when documents are removed, so a document added back later can
reuse its vectors.

Each batch of up to 256 new embeddings is committed to the cache as a
checkpoint. Each document is written in its own transaction. If a run stops
unexpectedly, run the same command again to resume:

- An incremental run marks any earlier run still recorded as `running` as
  `interrupted`, keeps the documents already committed, and redoes the rest
  using the cached vectors. If the search indexes were left incomplete, it
  rebuilds them.
- A rebuild resumes from the embedding batches checkpointed in the unfinished
  building database. The previous index remains in place until the rebuild
  finishes.

A run that fails with an exception is recorded as `failed`; the next
incremental run also continues from the committed work.

### Summary and Database Tables

At the end of every run, the console shows the number of added, changed, removed
and unchanged documents, the chunks embedded and reused, and the time spent in
each stage. The summary is also written to `rag_index_timing.log`. A full build
additionally writes per-file details to `rag_index_timing_summary.log`.

The DuckDB index contains these tables besides `chunks`:

| Table | Contents |
|---|---|
| `documents` | One row per PDF found, with its file hash, status and chunk count |
| `document_pages` | Extracted page content, stored as JSON blocks and plain text |
| `embedding_cache` | Cached vectors keyed by chunk hash, model and dimension |
| `ingestion_runs` | One row per run: mode, status (`running`, `success`, `failed` or `interrupted`), document and chunk counters, stage timings and error message |
| `index_meta` | Index metadata: index schema version (`schema_version` 2), embedding model and dimension, extractor, chunker version, migration origin and whether the search indexes need to be rebuilt |

## How It Works

1. **Download** — Fetches PDFs in parallel from two source types into temporary `_work` folders:
   - **MOS (authenticated):** Uses Playwright + Firefox to log into Oracle Support with 2FA once, then exports the authenticated session to N parallel worker browsers that pull docs from a shared queue into `func_docs_work/`. Worker count is controlled by `--workers` (default: 2).
   - **Public docs:** Scrapes PDF links from public `docs.oracle.com` pages and downloads them via HTTP into `<name>_work/`. Held back until MOS login completes, to keep the SSO handshake from fighting network-heavy public downloads.
2. **Diff (decoupled)** — Each source type runs its own diff immediately after its own download completes, without waiting for the other. Public doc diffs finish well before the slower MOS download completes.
3. **Checksum** — Generates `000_checksumfile.md` inside each work folder (MD5 hash per file, `000_checksumfile.md` itself excluded).
4. **Diff** — Compares hash sets between the work folder and the base folder's stored `000_checksumfile.md`. Only genuine content changes are reported — renamed-but-unchanged files are ignored. Changed documents are copied to a timestamped folder (`df_YYYYMMDDHHMM/`), with a Rich-formatted summary table.
5. **Sync** — Targeted update of the base folder: removes files whose hashes are gone, moves in new files, and updates `000_checksumfile.md`. Unchanged files are untouched. The work folder is then removed.

Sources are configured in `source/doc_sources.json`.

## Output

| Path | Description |
|---|---|
| `func_docs/` | Persistent MOS PDF baseline — updated after each run |
| `<name>_docs/` | Persistent public PDF baseline per source — updated after each run |
| `func_docs/000_checksumfile.md` | MD5 checksums of the current MOS baseline (used for next-run comparison) |
| `<name>_docs/000_checksumfile.md` | MD5 checksums of the current public baseline per source |
| `func_docs_work/` | Temporary download target for MOS docs — deleted after sync |
| `<name>_work/` | Temporary download target per public source — deleted after sync |
| `df_YYYYMMDDHHMM/` | Diff output: `*_new.*` and `*_old.*` pairs for changed files (only created when differences are detected) |

> **Note:** On the first run, base folders are empty, so all downloaded files will appear as new (`LEFT`) in the diff output.

## Development

```bash
# Install dev dependencies
uv sync --dev

# Lint and format
ruff check source/ --fix
ruff format source/

# Set up pre-commit hooks
pre-commit install
```
