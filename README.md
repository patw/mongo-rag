# MongoDB Multi-Tenant RAG Search Service

FastAPI service for ingesting **single Markdown documents** into a MongoDB parent/chunk RAG schema and exposing common downstream retrieval patterns:

- Markdown ingestion using LangChain markdown-aware chunking
- Basic chunk vector search with MongoDB Vector Search Automated Embedding
- Chunk hybrid search with `$rankFusion`
- Hybrid chunk search with parent retrieval
- Lexical search directly against parent documents

This service intentionally does **not** process PDFs, Word documents, HTML, or other source formats. The indexer input is always one complete Markdown document.

## Collections

The service uses two collections in `DB_NAME`:

- `parents` — one source document per record; stores URL, full Markdown text, title, metadata.
- `chunks` — retrieval units linked to `parents._id`; stores chunk text auto-embedded by MongoDB Vector Search.

## Requirements

- Python 3.11+
- MongoDB Atlas cluster with Search / Vector Search enabled. If you are new to Atlas, start here: [Get Started with MongoDB Atlas](https://www.mongodb.com/docs/atlas/getting-started/).
- MongoDB 8.0+ if using `$rankFusion`
- Atlas Search indexes created as described in [`SPEC.md`](./SPEC.md)
- Atlas Vector Search Automated Embedding index on `chunks.text` using Voyage AI `voyage-4`

## Setup

```bash
cd ~/dev/mongo-rag
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`:

```env
MONGODB_URI=mongodb+srv://<user>:<password>@<cluster-url>/?retryWrites=true&w=majority
DB_NAME=rag
```

## Run

Use the helper script:

```bash
./scripts/run_uvicorn.sh
```

Or run uvicorn directly:

```bash
uvicorn app:app --reload --host 0.0.0.0 --port 8000
```

The helper script reads `.env`, activates `.venv` if it exists, and supports overrides:

```bash
HOST=127.0.0.1 PORT=8080 RELOAD=false ./scripts/run_uvicorn.sh
```

Open API docs:

```text
http://localhost:8000/docs
```

## Create Atlas Search / Vector Search Indexes

Regular MongoDB, Atlas Search, and Atlas Vector Search indexes are created automatically on service startup.

The Atlas user in `MONGODB_URI` must have permission to create Search indexes. To disable automatic Atlas Search / Vector Search index creation, set `CREATE_SEARCH_INDEXES_ON_STARTUP=false`. Existing indexes are status-checked without blocking startup; missing indexes are created and waited on. To force startup to block until all indexes are queryable, set `WAIT_FOR_SEARCH_INDEXES_ON_STARTUP=true`.

Required index names used by default:

| Collection | Index name | Type |
|---|---|---|
| `chunks` | `chunks_vector_autoembed_voyage4_scalar` | `vectorSearch` |
| `chunks` | `chunks_text_search` | `search` |
| `parents` | `parents_text_search` | `search` |

## Command-Line Markdown Ingest

After starting the API, ingest a Markdown file from the command line:

```bash
python scripts/ingest_markdown.py README.md \
  --tenant-id tenant_acme \
  --namespace-id kb_public \
  --url https://docs.example.com/readme \
  --pretty
```

The script calls `POST /ingest/markdown`, derives a title from the first `#` heading when `--title` is omitted, and supports metadata:

```bash
python scripts/ingest_markdown.py docs/security.md \
  --tenant-id tenant_acme \
  --namespace-id kb_public \
  --url https://docs.example.com/security \
  --metadata '{"product":"security","language":"en"}'
```

Use `python scripts/ingest_markdown.py --help` for all options.

## Benchmark / Functional Test

A repeatable end-to-end benchmark script is included so users can validate their Atlas connection, index creation, ingestion, retrieval, and cleanup flow:

```bash
python scripts/benchmark.py
```

The benchmark process:

1. Loads `.env` and starts the FastAPI app with `TestClient`.
2. Creates or verifies regular MongoDB, Atlas Search, and Atlas Vector Search indexes.
3. Ingests five Markdown documents into the `parents` and `chunks` collections.
4. Validates parent reads, chunk reads, parent lexical search, chunk vector search, chunk hybrid search, and hybrid parent retrieval.
5. Polls briefly for asynchronous Atlas Search / Automated Embedding readiness after ingestion.
6. Prints latency metrics for every operation.
7. Deletes one parent via the API, then cleans up remaining benchmark data directly.

See [`BENCHMARK.md`](./BENCHMARK.md) for recorded results, expected timings, and additional script options such as `--no-cleanup`, `--tenant-id`, and polling controls.

## Endpoints

### Health

```http
GET /health
```

### Ingest Markdown

```http
POST /ingest/markdown
```

Example:

```bash
curl -X POST http://localhost:8000/ingest/markdown \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "tenant_acme",
    "namespace_id": "kb_public",
    "url": "https://docs.example.com/security/encryption-at-rest",
    "title": "Encryption at Rest",
    "markdown": "# Encryption at Rest\n\nEncryption at rest protects stored data...",
    "metadata": {"product": "security"},
    "replace_existing": true
  }'
```

### Basic Chunk Vector Search

```http
POST /search/chunks/vector
```

```bash
curl -X POST http://localhost:8000/search/chunks/vector \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "tenant_acme",
    "namespace_id": "kb_public",
    "query": "How does encryption at rest work?",
    "limit": 10
  }'
```

### Chunk Hybrid Search

```http
POST /search/chunks/hybrid
```

```bash
curl -X POST http://localhost:8000/search/chunks/hybrid \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "tenant_acme",
    "namespace_id": "kb_public",
    "query": "How does encryption at rest work?",
    "limit": 10,
    "vector_weight": 0.7,
    "lexical_weight": 0.3
  }'
```

### Hybrid Search with Parent Retrieval

```http
POST /search/chunks/hybrid-with-parents
```

```bash
curl -X POST http://localhost:8000/search/chunks/hybrid-with-parents \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "tenant_acme",
    "namespace_id": "kb_public",
    "query": "How does encryption at rest work?",
    "parent_limit": 5,
    "max_chunks_per_parent": 3
  }'
```

### Parent Lexical Search

```http
POST /search/parents/lexical
```

```bash
curl -X POST http://localhost:8000/search/parents/lexical \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "tenant_acme",
    "namespace_id": "kb_public",
    "query": "encryption at rest",
    "limit": 10
  }'
```

### Get Parent

```http
GET /parents/{parent_id}?tenant_id=tenant_acme&namespace_id=kb_public
```

### Get Parent Chunks

```http
GET /parents/{parent_id}/chunks?tenant_id=tenant_acme&namespace_id=kb_public
```

### Delete Parent and Chunks

```http
DELETE /parents/{parent_id}?tenant_id=tenant_acme&namespace_id=kb_public
```

## Multi-Tenant Safety

Every endpoint requires `tenant_id` and `namespace_id`. These are included in all query filters and parent lookups. In a production app, derive these values from trusted auth/session context rather than accepting them directly from untrusted users.

## License

This project is licensed under the MIT License. See [`LICENSE`](./LICENSE).

## Notes

- Automated Embedding is asynchronous. Newly ingested chunks may not be immediately available in vector search until the Vector Search index finishes processing them.
- `$rankFusion` can only fuse pipelines over the same collection. This service fuses vector and lexical searches on `chunks`, then optionally looks up parent documents.
- `num_candidates` defaults to `100` for every vector search path unless explicitly supplied.
