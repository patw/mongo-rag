# Detailed Specification: Multi-Tenant Parent-Retriever RAG on MongoDB Atlas

## 1. Goal

Build a multi-tenant retrieval layer using MongoDB Atlas Search and MongoDB Vector Search with:

- Two collections:
  - `chunks`
  - `parents`
- Automated Embedding on chunk text using Voyage AI `voyage-4`
- Scalar / int8 quantization for the vector index
- Tenant and namespace isolation for every retrieval path
- Hybrid chunk search using `$rankFusion`
- Parent retriever pattern:
  - Retrieve relevant child chunks first.
  - Optionally fetch parent documents for expanded context.
- Lexical search on:
  - `chunks.text`
  - `parents.text`, `parents.title`, and optionally `parents.url`

The implementation in this repository exposes these capabilities as one FastAPI service. It accepts a single, possibly large, Markdown document for ingestion and uses LangChain markdown-aware chunking. It does not include PDF, Word, HTML, or file processing.

---

## 2. MongoDB / Atlas Requirements

| Feature | Requirement |
|---|---|
| Atlas Search | Required |
| Atlas Vector Search | Required |
| Automated Embedding | Required |
| `$vectorSearch` with text query | Required |
| `$rankFusion` | MongoDB 8.0+; preview feature |
| Voyage AI model | `voyage-4` |
| Quantization | `scalar`, which is int8 quantization |
| Tenant filters | Required on every `$vectorSearch` and `$search` path |

With Automated Embedding, the source collection stores the text field. MongoDB Vector Search generates and manages embeddings internally for the indexed `autoEmbed` field. Therefore, `chunks` does **not** store an application-managed embedding array.

---

## 3. Collections

The service uses these collections in `DB_NAME`:

```javascript
parents
chunks
```

---

## 4. Data Model

## 4.1 `parents` Collection

The `parents` collection stores the original source Markdown document. It is the canonical document used for expanded RAG context.

### Sample document

```javascript
{
  _id: ObjectId("665f2a2f0d5f8c0012340001"),

  tenant_id: "tenant_acme",
  namespace_id: "kb_public",

  url: "https://docs.example.com/security/encryption-at-rest",
  canonical_url: "https://docs.example.com/security/encryption-at-rest",
  source_type: "markdown",

  title: "Encryption at Rest",
  text: "# Encryption at Rest\n\nEncryption at rest protects stored data...",

  metadata: {
    site: "docs.example.com",
    product: "security",
    language: "en"
  },

  document_version: "2026-06-16T10:00:00.000000+00:00",
  content_hash: "sha256:6a8b0f2d...",
  ingested_at: ISODate("2026-06-16T10:00:00Z"),
  updated_at: ISODate("2026-06-16T10:00:00Z")
}
```

### Required fields

| Field | Type | Required | Description |
|---|---:|---:|---|
| `_id` | `ObjectId` | Yes | Primary parent document id. Referenced by `chunks.parent_id`. |
| `tenant_id` | string / UUID | Yes | Tenant isolation key. |
| `namespace_id` | string / UUID | Yes | Namespace, corpus, project, workspace, or index partition key. |
| `url` | string | Yes | Source URL or canonical document locator. |
| `canonical_url` | string | Recommended | Canonicalized URL or original URL if none is supplied. |
| `title` | string | Recommended | Human-readable title. Derived from first `#` heading if omitted. |
| `text` | string | Yes | Full Markdown source document. |
| `metadata` | object | Optional | Arbitrary source metadata. |
| `content_hash` | string | Recommended | Used for dedupe/change detection. |
| `ingested_at` | date | Recommended | First ingestion timestamp. |
| `updated_at` | date | Recommended | Last update timestamp. |

---

## 4.2 `chunks` Collection

The `chunks` collection stores retrieval units. Each chunk belongs to one parent document.

### Sample document

```javascript
{
  _id: ObjectId("665f2a2f0d5f8c0012341001"),

  tenant_id: "tenant_acme",
  namespace_id: "kb_public",

  parent_id: ObjectId("665f2a2f0d5f8c0012340001"),

  chunk_index: 0,
  chunk_id: "665f2a2f0d5f8c0012340001:000000",

  text: "# Encryption at Rest\n\nEncryption at rest protects stored data by encrypting the underlying storage volume...",

  metadata: {
    title: "Encryption at Rest",
    url: "https://docs.example.com/security/encryption-at-rest",
    canonical_url: "https://docs.example.com/security/encryption-at-rest",
    heading_path: ["Encryption at Rest"],
    headers: {
      h1: "Encryption at Rest"
    },
    product: "security"
  },

  token_count: null,
  content_hash: "sha256:15c4cda7...",
  ingested_at: ISODate("2026-06-16T10:00:02Z"),
  updated_at: ISODate("2026-06-16T10:00:02Z")
}
```

### Required fields

| Field | Type | Required | Description |
|---|---:|---:|---|
| `_id` | `ObjectId` | Yes | Chunk document id. |
| `tenant_id` | string / UUID | Yes | Tenant isolation key. |
| `namespace_id` | string / UUID | Yes | Namespace isolation key. |
| `parent_id` | `ObjectId` | Yes | References `parents._id`. |
| `chunk_index` | integer | Yes | Order of chunk in parent. |
| `chunk_id` | string | Yes | Stable application-level chunk id. |
| `text` | string | Yes | Chunk text. This is auto-embedded. |
| `metadata` | object | Optional | Denormalized search/display metadata. |
| `token_count` | integer/null | Optional | Reserved for context budgeting. |
| `content_hash` | string | Recommended | Used for dedupe/change detection. |

---

## 5. Multi-Tenant Isolation Model

Every query must include:

```javascript
tenant_id: <tenantId>
namespace_id: <namespaceId>
```

This applies to:

1. `$vectorSearch.filter`
2. `$search.compound.filter`
3. `$lookup` to `parents`
4. Direct parent/chunk reads, updates, and deletes

Recommended production invariant:

```text
tenant_id + namespace_id should come from trusted auth/session context,
not directly from arbitrary end-user input.
```

---

## 6. Regular MongoDB Indexes

The FastAPI service creates these regular B-tree indexes on startup, along with the Atlas Search and Vector Search indexes defined below when `CREATE_SEARCH_INDEXES_ON_STARTUP=true`. Existing Search / Vector Search indexes are status-checked without blocking startup by default; missing indexes are created and waited on. Set `WAIT_FOR_SEARCH_INDEXES_ON_STARTUP=true` to block startup until all required Search / Vector Search indexes are queryable.

### `parents`

```javascript
db.parents.createIndex(
  { tenant_id: 1, namespace_id: 1, url: 1 },
  { name: "parents_tenant_namespace_url", unique: true }
)
```

```javascript
db.parents.createIndex(
  { tenant_id: 1, namespace_id: 1, content_hash: 1 },
  { name: "parents_tenant_namespace_content_hash" }
)
```

```javascript
db.parents.createIndex(
  { _id: 1, tenant_id: 1, namespace_id: 1 },
  { name: "parents_id_tenant_namespace" }
)
```

### `chunks`

```javascript
db.chunks.createIndex(
  { tenant_id: 1, namespace_id: 1, parent_id: 1, chunk_index: 1 },
  { name: "chunks_parent_order" }
)
```

```javascript
db.chunks.createIndex(
  { tenant_id: 1, namespace_id: 1, chunk_id: 1 },
  { name: "chunks_tenant_namespace_chunk_id", unique: true }
)
```

```javascript
db.chunks.createIndex(
  { tenant_id: 1, namespace_id: 1, content_hash: 1 },
  { name: "chunks_tenant_namespace_content_hash" }
)
```

---

## 7. Atlas Vector Search Index on `chunks`

### Purpose

This index:

- Auto-embeds `chunks.text`
- Uses Voyage AI `voyage-4`
- Uses scalar quantization, equivalent to int8 quantization
- Enables pre-filtering on:
  - `tenant_id`
  - `namespace_id`
  - optionally `parent_id`

### Index name

```text
chunks_vector_autoembed_voyage4_scalar
```

### Index type

```text
vectorSearch
```

### Index definition

```javascript
{
  "fields": [
    {
      "type": "autoEmbed",
      "modality": "text",
      "path": "text",
      "model": "voyage-4",
      "quantization": "scalar",
      "similarity": "dotProduct"
    },
    {
      "type": "filter",
      "path": "tenant_id"
    },
    {
      "type": "filter",
      "path": "namespace_id"
    },
    {
      "type": "filter",
      "path": "parent_id"
    }
  ]
}
```

### Creation example

```javascript
db.chunks.createSearchIndex(
  "chunks_vector_autoembed_voyage4_scalar",
  "vectorSearch",
  {
    "fields": [
      {
        "type": "autoEmbed",
        "modality": "text",
        "path": "text",
        "model": "voyage-4",
        "quantization": "scalar",
        "similarity": "dotProduct"
      },
      { "type": "filter", "path": "tenant_id" },
      { "type": "filter", "path": "namespace_id" },
      { "type": "filter", "path": "parent_id" }
    ]
  }
)
```

Notes:

- `quantization: "scalar"` is the int8 quantization mode.
- `dotProduct` is generally recommended for full-fidelity and scalar-quantized embeddings.
- If your Atlas UI/API does not expose `similarity` or `quantization` directly on `autoEmbed`, configure those options through the supported Automated Embedding controls. The logical requirement remains `voyage-4` + scalar/int8 quantization.

---

## 8. Atlas Search Index on `chunks`

### Purpose

Supports lexical chunk search and the lexical side of hybrid search.

### Index name

```text
chunks_text_search
```

### Index type

```text
search
```

### Index definition

```javascript
{
  "mappings": {
    "dynamic": false,
    "fields": {
      "text": {
        "type": "string",
        "analyzer": "lucene.standard"
      },
      "tenant_id": {
        "type": "token"
      },
      "namespace_id": {
        "type": "token"
      },
      "parent_id": {
        "type": "objectId"
      },
      "metadata": {
        "type": "document",
        "dynamic": true
      }
    }
  }
}
```

### Creation example

```javascript
db.chunks.createSearchIndex(
  "chunks_text_search",
  {
    "mappings": {
      "dynamic": false,
      "fields": {
        "text": { "type": "string", "analyzer": "lucene.standard" },
        "tenant_id": { "type": "token" },
        "namespace_id": { "type": "token" },
        "parent_id": { "type": "objectId" },
        "metadata": { "type": "document", "dynamic": true }
      }
    }
  }
)
```

---

## 9. Atlas Search Index on `parents`

### Purpose

Enables lexical search over parent documents.

### Index name

```text
parents_text_search
```

### Index type

```text
search
```

### Index definition

```javascript
{
  "mappings": {
    "dynamic": false,
    "fields": {
      "title": {
        "type": "string",
        "analyzer": "lucene.standard"
      },
      "text": {
        "type": "string",
        "analyzer": "lucene.standard"
      },
      "url": {
        "type": "string",
        "analyzer": "lucene.keyword"
      },
      "tenant_id": {
        "type": "token"
      },
      "namespace_id": {
        "type": "token"
      },
      "source_type": {
        "type": "token"
      },
      "metadata": {
        "type": "document",
        "dynamic": true
      }
    }
  }
}
```

### Creation example

```javascript
db.parents.createSearchIndex(
  "parents_text_search",
  {
    "mappings": {
      "dynamic": false,
      "fields": {
        "title": { "type": "string", "analyzer": "lucene.standard" },
        "text": { "type": "string", "analyzer": "lucene.standard" },
        "url": { "type": "string", "analyzer": "lucene.keyword" },
        "tenant_id": { "type": "token" },
        "namespace_id": { "type": "token" },
        "source_type": { "type": "token" },
        "metadata": { "type": "document", "dynamic": true }
      }
    }
  }
)
```

---

## 10. Retrieval Patterns Exposed by the Service

## 10.1 Vector-only chunk search

Endpoint:

```http
POST /search/chunks/vector
```

Logical pipeline:

```javascript
db.chunks.aggregate([
  {
    $vectorSearch: {
      index: "chunks_vector_autoembed_voyage4_scalar",
      path: "text",
      query: queryText,
      model: "voyage-4",
      filter: {
        $and: [
          { tenant_id: tenantId },
          { namespace_id: namespaceId }
        ]
      },
      numCandidates: 1000,
      limit: 20
    }
  },
  {
    $project: {
      _id: 1,
      tenant_id: 1,
      namespace_id: 1,
      parent_id: 1,
      chunk_index: 1,
      chunk_id: 1,
      text: 1,
      metadata: 1,
      score: { $meta: "vectorSearchScore" }
    }
  }
])
```

---

## 10.2 Hybrid chunk search with `$rankFusion`

Endpoint:

```http
POST /search/chunks/hybrid
```

Logical pipeline:

```javascript
db.chunks.aggregate([
  {
    $rankFusion: {
      input: {
        pipelines: {
          vector: [
            {
              $vectorSearch: {
                index: "chunks_vector_autoembed_voyage4_scalar",
                path: "text",
                query: queryText,
                model: "voyage-4",
                filter: {
                  $and: [
                    { tenant_id: tenantId },
                    { namespace_id: namespaceId }
                  ]
                },
                numCandidates: 1000,
                limit: 50
              }
            }
          ],
          lexical: [
            {
              $search: {
                index: "chunks_text_search",
                compound: {
                  filter: [
                    { equals: { path: "tenant_id", value: tenantId } },
                    { equals: { path: "namespace_id", value: namespaceId } }
                  ],
                  must: [
                    { text: { path: "text", query: queryText } }
                  ]
                }
              }
            },
            { $limit: 50 }
          ]
        }
      },
      combination: {
        weights: {
          vector: 0.7,
          lexical: 0.3
        }
      },
      scoreDetails: false
    }
  },
  { $limit: 10 }
])
```

Important `$rankFusion` restriction: input pipelines must be selection/ranking pipelines and should not modify documents. Put projection, grouping, lookup, or other transformation stages after `$rankFusion`.

---

## 10.3 Hybrid chunk search with parent retrieval

Endpoint:

```http
POST /search/chunks/hybrid-with-parents
```

The service:

1. Runs hybrid search on `chunks`.
2. Takes candidate chunks.
3. Sorts by fused score.
4. Groups by `parent_id`.
5. Keeps the top N chunks per parent.
6. Looks up the parent document with tenant/namespace validation.
7. Returns parent context plus evidence chunks.

This implements the parent retriever pattern.

---

## 10.4 Parent lexical search

Endpoint:

```http
POST /search/parents/lexical
```

Logical pipeline:

```javascript
db.parents.aggregate([
  {
    $search: {
      index: "parents_text_search",
      compound: {
        filter: [
          { equals: { path: "tenant_id", value: tenantId } },
          { equals: { path: "namespace_id", value: namespaceId } }
        ],
        should: [
          {
            text: {
              path: "title",
              query: queryText,
              score: { boost: { value: 3 } }
            }
          },
          { text: { path: "text", query: queryText } },
          {
            text: {
              path: "url",
              query: queryText,
              score: { boost: { value: 0.5 } }
            }
          }
        ],
        minimumShouldMatch: 1
      }
    }
  },
  { $limit: 10 }
])
```

---

## 11. FastAPI Endpoint Summary

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Validate service and MongoDB connectivity. |
| `POST` | `/ingest/markdown` | Upsert parent, chunk Markdown, insert chunks. |
| `POST` | `/search/chunks/vector` | Basic chunk vector search. |
| `POST` | `/search/chunks/hybrid` | Hybrid chunk search using `$rankFusion`. |
| `POST` | `/search/chunks/hybrid-with-parents` | Hybrid chunk search grouped by parent and joined to parent docs. |
| `POST` | `/search/parents/lexical` | Lexical search over only parent documents. |
| `GET` | `/parents/{parent_id}` | Tenant-validated parent fetch. |
| `GET` | `/parents/{parent_id}/chunks` | Tenant-validated ordered chunk fetch. |
| `DELETE` | `/parents/{parent_id}` | Tenant-validated delete of one parent and its chunks. |

---

## 12. Ingestion Behavior

Endpoint:

```http
POST /ingest/markdown
```

Request body:

```json
{
  "tenant_id": "tenant_acme",
  "namespace_id": "kb_public",
  "url": "https://docs.example.com/security/encryption-at-rest",
  "canonical_url": "https://docs.example.com/security/encryption-at-rest",
  "title": "Encryption at Rest",
  "markdown": "# Encryption at Rest\n\nEncryption at rest protects stored data...",
  "source_type": "markdown",
  "metadata": {
    "product": "security"
  },
  "chunk_size": 1200,
  "chunk_overlap": 150,
  "replace_existing": true
}
```

Implementation details:

1. The service upserts one `parents` document by:

```javascript
{ tenant_id, namespace_id, url }
```

2. It stores the full Markdown as `parents.text`.
3. It derives `title` from the first `#` heading if no title is supplied.
4. It computes a SHA-256 `content_hash`.
5. If `replace_existing` is true, it deletes old chunks for the parent.
6. It chunks the Markdown with LangChain:
   - `MarkdownHeaderTextSplitter`
   - then `RecursiveCharacterTextSplitter`
7. It inserts chunk documents linked to `parent_id`.
8. Atlas Vector Search Automated Embedding asynchronously embeds/indexes `chunks.text`.

---

## 13. Recommended Retrieval Defaults

```json
{
  "embedding_model": "voyage-4",
  "quantization": "scalar",
  "vector_similarity": "dotProduct",
  "chunk_size_chars": 1200,
  "chunk_overlap_chars": 150,
  "hybrid_vector_weight": 0.7,
  "hybrid_lexical_weight": 0.3,
  "vector_num_candidates": 100,
  "chunk_retrieval_limit": 50,
  "final_parent_limit": 10,
  "max_chunks_per_parent": 3
}
```

---

## 14. Operational Notes

- Automated Embedding is asynchronous. Newly inserted chunks may take time to become queryable in vector search.
- `$rankFusion` can fuse pipelines only over the same collection. This design fuses vector and lexical retrieval on `chunks`, then joins `parents` afterward.
- `numCandidates` defaults to `100` in the service, then can be tuned per request for recall/latency.
- Use dedicated Atlas Search Nodes for production workloads.
- Monitor Automated Embedding token usage, rate limits, index state, and indexing lag.
- Always include `tenant_id` and `namespace_id` in every query path.
