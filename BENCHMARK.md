# Benchmark Results

This document records an end-to-end functional benchmark of the MongoDB Multi-Tenant RAG Search Service using the flows documented in [`README.md`](./README.md) and [`SPEC.md`](./SPEC.md).

## Environment

| Item | Value |
|---|---|
| Date | 2026-06-16 |
| Host | `M-FLM7GJFY76` |
| OS | Darwin 25.5.0 |
| Python | 3.13.12 |
| MongoDB database | `raghybridparent` |
| PyMongo | 4.10.1 |
| Test method | FastAPI `TestClient`, importing `app.py` directly |
| Test data | 5 small Markdown documents, 15 chunks total |
| Cleanup | Test tenant data deleted after benchmark |

## How to Run

From the repository root:

```bash
cd ~/dev/mongo-rag
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scripts/benchmark.py
```

The script uses the `.env` file, starts the FastAPI app through `TestClient`, creates/verifies indexes during startup, ingests benchmark documents, polls Search/Vector Search until newly ingested data is queryable, runs all retrieval endpoints, deletes one parent through the API, and then removes remaining benchmark data directly from MongoDB.

Useful options:

```bash
python scripts/benchmark.py --help
python scripts/benchmark.py --no-cleanup
python scripts/benchmark.py --tenant-id tenant_benchmark_manual
python scripts/benchmark.py --search-poll-interval 2
```

## Index Creation / Verification

The app created or verified the following indexes.

### Regular MongoDB Indexes

`parents`:

- `_id_`
- `parents_tenant_namespace_url`
- `parents_tenant_namespace_content_hash`
- `parents_id_tenant_namespace`

`chunks`:

- `_id_`
- `chunks_parent_order`
- `chunks_tenant_namespace_chunk_id`
- `chunks_tenant_namespace_content_hash`

### Atlas Search / Vector Search Indexes

`chunks`:

- `chunks_text_search` — `search`, `READY`, `queryable=true`
- `chunks_vector_autoembed_voyage4_scalar` — `vectorSearch`, `READY`, `queryable=true`

`parents`:

- `parents_text_search` — `search`, `READY`, `queryable=true`

Initial Atlas Search / Vector Search index creation and readiness polling took approximately:

```text
99.3 seconds
```

Subsequent startup with existing queryable indexes took approximately:

```text
862-975 ms
```

## Functional Coverage

The benchmark exercises these endpoints:

| Endpoint | Purpose | Result |
|---|---|---|
| `GET /health` | Connectivity check | Passed |
| `POST /ingest/markdown` | Ingest Markdown and create chunks | Passed |
| `GET /parents/{parent_id}` | Fetch tenant-scoped parent | Passed |
| `GET /parents/{parent_id}/chunks` | Fetch ordered tenant-scoped chunks | Passed |
| `POST /search/parents/lexical` | Parent lexical search | Passed |
| `POST /search/chunks/vector` | Chunk vector search with Automated Embedding | Passed |
| `POST /search/chunks/hybrid` | `$rankFusion` chunk hybrid search | Passed |
| `POST /search/chunks/hybrid-with-parents` | Hybrid search grouped by parent | Passed |
| `DELETE /parents/{parent_id}` | Delete parent and chunks | Passed |

## Test Corpus

The benchmark inserts five Markdown documents:

1. `Encryption at Rest`
2. `Network Security`
3. `Backup and Restore`
4. `Access Control`
5. `Incident Response`

With benchmark chunking settings:

```json
{
  "chunk_size": 300,
  "chunk_overlap": 50
}
```

Each document produced 3 chunks in the benchmark run.

## Manual Benchmark Run

This run was performed after the initial index creation.

### Search Readiness

Atlas Search indexing and Vector Search Automated Embedding are asynchronous after inserts.

Observed readiness:

| Search path | Attempts until first results | Poll interval |
|---|---:|---:|
| Parent lexical search | 3 | 5 seconds |
| Chunk vector search | 3 | 5 seconds |

### Latency Metrics

| Operation | Count | Min | Median | Max |
|---|---:|---:|---:|---:|
| `/health` | 1 | 305.1 ms | 305.1 ms | 305.1 ms |
| `/ingest/markdown` | 5 | 85.1 ms | 92.8 ms | 107.1 ms |
| `/parents/{id}` | 1 | 34.4 ms | 34.4 ms | 34.4 ms |
| `/parents/{id}/chunks` | 1 | 28.6 ms | 28.6 ms | 28.6 ms |
| `/search/parents/lexical` | 3 | 46.7 ms | 204.3 ms | 413.9 ms |
| `/search/chunks/vector` | 3 | 213.0 ms | 220.9 ms | 438.6 ms |
| `/search/chunks/hybrid` | 1 | 234.1 ms | 234.1 ms | 234.1 ms |
| `/search/chunks/hybrid-with-parents` | 1 | 290.0 ms | 290.0 ms | 290.0 ms |
| `/parents/{id}` delete | 1 | 73.2 ms | 73.2 ms | 73.2 ms |

### Result Quality Check

Query:

```text
key rotation encryption at rest
```

Top parent lexical result:

```text
Encryption at Rest
```

Query:

```text
rotating encryption keys at rest
```

Top vector/hybrid result:

```text
Encryption at Rest
```

Top matching chunk was the `Key Rotation` section:

```text
Key rotation replaces encryption keys on a schedule. Customer managed keys can be rotated every ninety days without re-encrypting every document.
```

Cleanup result:

```json
{
  "parents": 4,
  "chunks": 12
}
```

The API delete endpoint removed one parent and its 3 chunks first; direct cleanup removed the remaining 4 parents and 12 chunks.

## Script Validation Run

After adding [`scripts/benchmark.py`](./scripts/benchmark.py), the same benchmark was run again with shortened polling limits:

```bash
python scripts/benchmark.py --search-poll-attempts 6 --vector-poll-attempts 12
```

### Search Readiness

| Search path | Attempts until first results | Poll interval |
|---|---:|---:|
| Parent lexical search | 4 | 5 seconds |
| Chunk vector search | 5 | 5 seconds |

### Latency Metrics

| Operation | Count | Min | Median | Max |
|---|---:|---:|---:|---:|
| `health` | 1 | 41.3 ms | 41.3 ms | 41.3 ms |
| `ingest/markdown` | 5 | 90.5 ms | 104.2 ms | 114.2 ms |
| `get_parent` | 1 | 30.4 ms | 30.4 ms | 30.4 ms |
| `get_parent_chunks` | 1 | 26.7 ms | 26.7 ms | 26.7 ms |
| `search/parents/lexical` | 4 | 43.3 ms | 44.6 ms | 59.5 ms |
| `search/chunks/vector` | 5 | 186.8 ms | 221.1 ms | 286.1 ms |
| `search/chunks/hybrid` | 1 | 285.8 ms | 285.8 ms | 285.8 ms |
| `search/chunks/hybrid-with-parents` | 1 | 242.9 ms | 242.9 ms | 242.9 ms |
| `delete_parent` | 1 | 69.3 ms | 69.3 ms | 69.3 ms |

Startup completed in:

```text
975.0 ms
```

Cleanup result:

```text
parents=4, chunks=12
```

## Notes

- Atlas Search and Vector Search Automated Embedding are eventually consistent after writes. The benchmark polls until search results appear.
- The first run on a new database may take around a minute or more while Atlas builds Search / Vector Search indexes.
- Subsequent runs should be faster because indexes already exist and are queryable.
- The script defaults to cleanup enabled. Use `--no-cleanup` only when you want to inspect generated benchmark documents manually.
