from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Literal

from bson import ObjectId
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter
from pydantic import BaseModel, Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict
from pymongo import MongoClient, ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError
from pymongo.operations import SearchIndexModel


class Settings(BaseSettings):
    mongodb_uri: str = Field(alias="MONGODB_URI")
    db_name: str = Field(alias="DB_NAME")
    app_name: str = Field(default="mongo-rag", alias="APP_NAME")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    create_search_indexes_on_startup: bool = Field(default=True, alias="CREATE_SEARCH_INDEXES_ON_STARTUP")
    wait_for_search_indexes_on_startup: bool = Field(default=False, alias="WAIT_FOR_SEARCH_INDEXES_ON_STARTUP")
    search_index_poll_timeout_seconds: int = Field(default=300, alias="SEARCH_INDEX_POLL_TIMEOUT_SECONDS")
    search_index_poll_interval_seconds: int = Field(default=5, alias="SEARCH_INDEX_POLL_INTERVAL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
logger = logging.getLogger(settings.app_name)

client = MongoClient(settings.mongodb_uri, appname=settings.app_name)
db = client[settings.db_name]
parents: Collection = db["parents"]
chunks: Collection = db["chunks"]


CHUNKS_VECTOR_INDEX_NAME = "chunks_vector_autoembed_voyage4_scalar"
CHUNKS_TEXT_INDEX_NAME = "chunks_text_search"
PARENTS_TEXT_INDEX_NAME = "parents_text_search"
DEFAULT_VECTOR_NUM_CANDIDATES = 100


app = FastAPI(
    title="MongoDB Multi-Tenant RAG Search Service",
    version="0.1.0",
    description="FastAPI service for Markdown ingestion into parent/chunk collections and MongoDB Atlas Vector/Search retrieval patterns.",
)


# -----------------------------
# JSON / BSON helpers
# -----------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class PyObjectId(str):
    """String representation of a MongoDB ObjectId for API payloads."""


def oid_to_str(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [oid_to_str(v) for v in value]
    if isinstance(value, dict):
        return {k: oid_to_str(v) for k, v in value.items()}
    return value


def parse_object_id(value: str, field_name: str = "id") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: expected ObjectId hex string")
    return ObjectId(value)


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


# -----------------------------
# API models
# -----------------------------


class IngestMarkdownRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1)
    namespace_id: str = Field(..., min_length=1)
    markdown: str = Field(..., min_length=1, description="Single markdown source document. No PDF/Word processing is performed.")

    url: str = Field(..., min_length=1)
    canonical_url: str | None = None
    title: str | None = None
    source_type: str = "markdown"
    metadata: dict[str, Any] = Field(default_factory=dict)

    chunk_size: int = Field(default=1200, ge=200, le=10000, description="Character target for recursive chunking after markdown header splitting.")
    chunk_overlap: int = Field(default=150, ge=0, le=2000)
    replace_existing: bool = Field(default=True, description="If true, deletes existing chunks for the parent URL before inserting new chunks.")


class IngestMarkdownResponse(BaseModel):
    parent_id: str
    chunks_inserted: int
    content_hash: str
    replaced_existing: bool


class SearchRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1)
    namespace_id: str = Field(..., min_length=1)
    query: str = Field(..., min_length=1)
    limit: int = Field(default=10, ge=1, le=100)


class VectorSearchRequest(SearchRequest):
    num_candidates: int = Field(default=DEFAULT_VECTOR_NUM_CANDIDATES, ge=1, le=100000)
    model: str = "voyage-4"
    index_name: str = CHUNKS_VECTOR_INDEX_NAME


class HybridSearchRequest(SearchRequest):
    vector_limit: int = Field(default=50, ge=1, le=500)
    lexical_limit: int = Field(default=50, ge=1, le=500)
    num_candidates: int = Field(default=DEFAULT_VECTOR_NUM_CANDIDATES, ge=1, le=100000)
    vector_weight: float = Field(default=0.7, ge=0)
    lexical_weight: float = Field(default=0.3, ge=0)
    model: str = "voyage-4"
    vector_index_name: str = CHUNKS_VECTOR_INDEX_NAME
    chunk_search_index_name: str = CHUNKS_TEXT_INDEX_NAME
    score_details: bool = False


class HybridParentSearchRequest(HybridSearchRequest):
    parent_limit: int = Field(default=10, ge=1, le=100)
    max_chunks_per_parent: int = Field(default=3, ge=1, le=20)
    candidate_chunk_limit: int = Field(default=50, ge=1, le=500)


class ParentLexicalSearchRequest(SearchRequest):
    parent_search_index_name: str = PARENTS_TEXT_INDEX_NAME


class DeleteParentRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1)
    namespace_id: str = Field(..., min_length=1)
    parent_id: str = Field(..., min_length=24, max_length=24)


# -----------------------------
# Startup index helpers
# -----------------------------


@app.on_event("startup")
def startup() -> None:
    try:
        client.admin.command("ping")
        ensure_regular_indexes()
        if settings.create_search_indexes_on_startup:
            ensure_search_indexes()
        logger.info("Connected to MongoDB database '%s'", settings.db_name)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Startup failed")
        raise exc


@app.on_event("shutdown")
def shutdown() -> None:
    client.close()


def ensure_regular_indexes() -> None:
    """Create regular B-tree indexes."""
    parents.create_index(
        [("tenant_id", 1), ("namespace_id", 1), ("url", 1)],
        name="parents_tenant_namespace_url",
        unique=True,
    )
    parents.create_index(
        [("tenant_id", 1), ("namespace_id", 1), ("content_hash", 1)],
        name="parents_tenant_namespace_content_hash",
    )
    parents.create_index(
        [("_id", 1), ("tenant_id", 1), ("namespace_id", 1)],
        name="parents_id_tenant_namespace",
    )

    chunks.create_index(
        [("tenant_id", 1), ("namespace_id", 1), ("parent_id", 1), ("chunk_index", 1)],
        name="chunks_parent_order",
    )
    chunks.create_index(
        [("tenant_id", 1), ("namespace_id", 1), ("chunk_id", 1)],
        name="chunks_tenant_namespace_chunk_id",
        unique=True,
    )
    chunks.create_index(
        [("tenant_id", 1), ("namespace_id", 1), ("content_hash", 1)],
        name="chunks_tenant_namespace_content_hash",
    )


def search_index_models() -> dict[str, list[SearchIndexModel]]:
    """Atlas Search and Vector Search index definitions required by the application."""
    return {
        "chunks": [
            SearchIndexModel(
                definition={
                    "fields": [
                        {
                            "type": "autoEmbed",
                            "modality": "text",
                            "path": "text",
                            "model": "voyage-4",
                            "quantization": "scalar",
                            "similarity": "dotProduct",
                        },
                        {"type": "filter", "path": "tenant_id"},
                        {"type": "filter", "path": "namespace_id"},
                        {"type": "filter", "path": "parent_id"},
                    ]
                },
                name=CHUNKS_VECTOR_INDEX_NAME,
                type="vectorSearch",
            ),
            SearchIndexModel(
                definition={
                    "mappings": {
                        "dynamic": False,
                        "fields": {
                            "text": {"type": "string", "analyzer": "lucene.standard"},
                            "tenant_id": {"type": "token"},
                            "namespace_id": {"type": "token"},
                            "parent_id": {"type": "objectId"},
                            "metadata": {"type": "document", "dynamic": True},
                        },
                    }
                },
                name=CHUNKS_TEXT_INDEX_NAME,
                type="search",
            ),
        ],
        "parents": [
            SearchIndexModel(
                definition={
                    "mappings": {
                        "dynamic": False,
                        "fields": {
                            "title": {"type": "string", "analyzer": "lucene.standard"},
                            "text": {"type": "string", "analyzer": "lucene.standard"},
                            "url": {"type": "string", "analyzer": "lucene.keyword"},
                            "tenant_id": {"type": "token"},
                            "namespace_id": {"type": "token"},
                            "source_type": {"type": "token"},
                            "metadata": {"type": "document", "dynamic": True},
                        },
                    }
                },
                name=PARENTS_TEXT_INDEX_NAME,
                type="search",
            )
        ],
    }


def ensure_search_indexes() -> None:
    """Create required Atlas Search and Vector Search indexes if they do not already exist."""
    collection_by_name = {"chunks": chunks, "parents": parents}

    for collection_name, models in search_index_models().items():
        collection = collection_by_name[collection_name]
        existing_indexes = list(collection.list_search_indexes())
        existing_names = {index.get("name") for index in existing_indexes}
        expected_names = [model.document["name"] for model in models]
        missing_models = [model for model in models if model.document["name"] not in existing_names]

        if missing_models:
            created_names = collection.create_search_indexes(models=missing_models)
            logger.info(
                "Created Atlas Search indexes on %s.%s: %s",
                settings.db_name,
                collection_name,
                ", ".join(created_names),
            )
        else:
            logger.info("Atlas Search indexes already exist on %s.%s", settings.db_name, collection_name)

        log_search_index_status(collection, expected_names)
        if settings.wait_for_search_indexes_on_startup or missing_models:
            wait_for_search_indexes(collection, expected_names)


def log_search_index_status(collection: Collection, index_names: list[str]) -> None:
    """Log current Search/Vector Search index state without blocking startup."""
    expected = set(index_names)
    seen = set()
    for index in collection.list_search_indexes():
        name = index.get("name")
        if name not in expected:
            continue
        seen.add(name)
        logger.info(
            "Atlas Search index %s.%s status=%s queryable=%s",
            collection.name,
            name,
            index.get("status"),
            index.get("queryable"),
        )

    missing = expected - seen
    if missing:
        logger.warning("Atlas Search indexes missing from %s: %s", collection.name, ", ".join(sorted(missing)))


def wait_for_search_indexes(collection: Collection, index_names: list[str]) -> None:
    """Wait until Atlas reports all required Search/Vector Search indexes as queryable."""
    pending = set(index_names)
    deadline = time.monotonic() + settings.search_index_poll_timeout_seconds

    while pending:
        for index in collection.list_search_indexes():
            name = index.get("name")
            if name in pending and index.get("queryable") is True:
                pending.remove(name)
                logger.info("Atlas Search index %s.%s is queryable", collection.name, name)

        if not pending:
            return

        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for Atlas Search indexes on {collection.name} to become queryable: "
                f"{', '.join(sorted(pending))}"
            )

        logger.info(
            "Waiting for Atlas Search indexes on %s to become queryable: %s",
            collection.name,
            ", ".join(sorted(pending)),
        )
        time.sleep(settings.search_index_poll_interval_seconds)


# -----------------------------
# Markdown chunking
# -----------------------------


HEADER_SPLITTER = MarkdownHeaderTextSplitter(
    headers_to_split_on=[
        ("#", "h1"),
        ("##", "h2"),
        ("###", "h3"),
        ("####", "h4"),
        ("#####", "h5"),
        ("######", "h6"),
    ],
    strip_headers=False,
)


def derive_title(markdown: str, fallback_url: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped.removeprefix("# ").strip() or fallback_url
    return fallback_url


def split_markdown(markdown: str, chunk_size: int, chunk_overlap: int) -> list[dict[str, Any]]:
    """Split markdown with LangChain markdown header splitting, then recursive text splitting."""
    recursive = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
    )

    header_docs = HEADER_SPLITTER.split_text(markdown)
    output: list[dict[str, Any]] = []

    for header_doc in header_docs:
        sub_docs = recursive.create_documents([header_doc.page_content], metadatas=[header_doc.metadata])
        for sub_doc in sub_docs:
            text = sub_doc.page_content.strip()
            if not text:
                continue
            output.append({"text": text, "header_metadata": sub_doc.metadata})

    # Fallback for edge cases where markdown splitter returns no content.
    if not output and markdown.strip():
        for sub_doc in recursive.create_documents([markdown]):
            text = sub_doc.page_content.strip()
            if text:
                output.append({"text": text, "header_metadata": {}})

    return output


def heading_path(header_metadata: dict[str, Any]) -> list[str]:
    return [header_metadata[k] for k in ["h1", "h2", "h3", "h4", "h5", "h6"] if k in header_metadata]


# -----------------------------
# Pipeline builders
# -----------------------------


def vector_stage(req: VectorSearchRequest | HybridSearchRequest, limit: int | None = None) -> dict[str, Any]:
    final_limit = limit if limit is not None else req.limit
    return {
        "$vectorSearch": {
            "index": getattr(req, "vector_index_name", getattr(req, "index_name", CHUNKS_VECTOR_INDEX_NAME)),
            "path": "text",
            "query": req.query,
            "model": req.model,
            "filter": {
                "$and": [
                    {"tenant_id": req.tenant_id},
                    {"namespace_id": req.namespace_id},
                ]
            },
            "numCandidates": req.num_candidates,
            "limit": final_limit,
        }
    }


def chunk_lexical_search_stage(req: HybridSearchRequest, limit: int | None = None) -> list[dict[str, Any]]:
    return [
        {
            "$search": {
                "index": req.chunk_search_index_name,
                "compound": {
                    "filter": [
                        {"equals": {"path": "tenant_id", "value": req.tenant_id}},
                        {"equals": {"path": "namespace_id", "value": req.namespace_id}},
                    ],
                    "must": [
                        {"text": {"path": "text", "query": req.query}},
                    ],
                },
            }
        },
        {"$limit": limit if limit is not None else req.limit},
    ]


def rank_fusion_stage(req: HybridSearchRequest) -> dict[str, Any]:
    return {
        "$rankFusion": {
            "input": {
                "pipelines": {
                    "vector": [vector_stage(req, req.vector_limit)],
                    "lexical": chunk_lexical_search_stage(req, req.lexical_limit),
                }
            },
            "combination": {
                "weights": {
                    "vector": req.vector_weight,
                    "lexical": req.lexical_weight,
                }
            },
            "scoreDetails": req.score_details,
        }
    }


def parent_lookup_stage() -> dict[str, Any]:
    return {
        "$lookup": {
            "from": "parents",
            "let": {
                "parentId": "$parent_id",
                "tenantId": "$tenant_id",
                "namespaceId": "$namespace_id",
            },
            "pipeline": [
                {
                    "$match": {
                        "$expr": {
                            "$and": [
                                {"$eq": ["$_id", "$$parentId"]},
                                {"$eq": ["$tenant_id", "$$tenantId"]},
                                {"$eq": ["$namespace_id", "$$namespaceId"]},
                            ]
                        }
                    }
                },
                {
                    "$project": {
                        "_id": 1,
                        "tenant_id": 1,
                        "namespace_id": 1,
                        "url": 1,
                        "canonical_url": 1,
                        "title": 1,
                        "text": 1,
                        "metadata": 1,
                    }
                },
            ],
            "as": "parent",
        }
    }


def aggregate_or_400(collection: Collection, pipeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        return [oid_to_str(doc) for doc in collection.aggregate(pipeline)]
    except OperationFailure as exc:
        logger.exception("MongoDB aggregation failed")
        raise HTTPException(
            status_code=400,
            detail={
                "message": "MongoDB aggregation failed. Verify Atlas Search/Vector Search indexes exist and are queryable.",
                "error": str(exc),
            },
        ) from exc
    except PyMongoError as exc:
        logger.exception("MongoDB operation failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# -----------------------------
# Routes
# -----------------------------


@app.get("/health")
def health() -> dict[str, Any]:
    try:
        client.admin.command("ping")
        return {"ok": True, "db_name": settings.db_name}
    except PyMongoError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/ingest/markdown", response_model=IngestMarkdownResponse, status_code=status.HTTP_201_CREATED)
def ingest_markdown(req: IngestMarkdownRequest) -> IngestMarkdownResponse:
    canonical_url = req.canonical_url or req.url
    title = req.title or derive_title(req.markdown, req.url)
    content_hash = sha256_text(req.markdown)
    current_time = now_utc()

    parent_doc = {
        "tenant_id": req.tenant_id,
        "namespace_id": req.namespace_id,
        "url": req.url,
        "canonical_url": canonical_url,
        "source_type": req.source_type,
        "title": title,
        "text": req.markdown,
        "metadata": req.metadata,
        "document_version": current_time.isoformat(),
        "content_hash": content_hash,
        "updated_at": current_time,
        "$setOnInsert": {"ingested_at": current_time},
    }

    update_doc = {
        "$set": {k: v for k, v in parent_doc.items() if k != "$setOnInsert"},
        "$setOnInsert": parent_doc["$setOnInsert"],
    }

    try:
        parent = parents.find_one_and_update(
            {"tenant_id": req.tenant_id, "namespace_id": req.namespace_id, "url": req.url},
            update_doc,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError as exc:
        raise HTTPException(status_code=409, detail="Duplicate parent URL for tenant/namespace") from exc
    except PyMongoError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if parent is None:
        raise HTTPException(status_code=500, detail="Parent upsert failed")

    parent_id = parent["_id"]

    if req.replace_existing:
        chunks.delete_many({"tenant_id": req.tenant_id, "namespace_id": req.namespace_id, "parent_id": parent_id})

    split_chunks = split_markdown(req.markdown, req.chunk_size, req.chunk_overlap)
    chunk_docs = []
    for index, chunk in enumerate(split_chunks):
        chunk_text = chunk["text"]
        headers = chunk["header_metadata"]
        chunk_docs.append(
            {
                "tenant_id": req.tenant_id,
                "namespace_id": req.namespace_id,
                "parent_id": parent_id,
                "chunk_index": index,
                "chunk_id": f"{str(parent_id)}:{index:06d}",
                "text": chunk_text,
                "metadata": {
                    "title": title,
                    "url": req.url,
                    "canonical_url": canonical_url,
                    "heading_path": heading_path(headers),
                    "headers": headers,
                    **req.metadata,
                },
                "token_count": None,
                "content_hash": sha256_text(chunk_text),
                "ingested_at": current_time,
                "updated_at": current_time,
            }
        )

    if chunk_docs:
        try:
            chunks.insert_many(chunk_docs, ordered=True)
        except DuplicateKeyError as exc:
            raise HTTPException(
                status_code=409,
                detail="Duplicate chunk IDs. Use replace_existing=true or ingest with a different URL.",
            ) from exc
        except PyMongoError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    return IngestMarkdownResponse(
        parent_id=str(parent_id),
        chunks_inserted=len(chunk_docs),
        content_hash=content_hash,
        replaced_existing=req.replace_existing,
    )


@app.post("/search/chunks/vector")
def search_chunks_vector(req: VectorSearchRequest) -> dict[str, Any]:
    pipeline = [
        vector_stage(req),
        {
            "$project": {
                "_id": 1,
                "tenant_id": 1,
                "namespace_id": 1,
                "parent_id": 1,
                "chunk_index": 1,
                "chunk_id": 1,
                "text": 1,
                "metadata": 1,
                "score": {"$meta": "vectorSearchScore"},
            }
        },
    ]
    return {"results": aggregate_or_400(chunks, pipeline)}


@app.post("/search/chunks/hybrid")
def search_chunks_hybrid(req: HybridSearchRequest) -> dict[str, Any]:
    project: dict[str, Any] = {
        "_id": 1,
        "tenant_id": 1,
        "namespace_id": 1,
        "parent_id": 1,
        "chunk_index": 1,
        "chunk_id": 1,
        "text": 1,
        "metadata": 1,
        "rank_fusion_score": {"$meta": "score"},
    }
    if req.score_details:
        project["score_details"] = {"$meta": "scoreDetails"}

    pipeline = [
        rank_fusion_stage(req),
        {"$limit": req.limit},
        {"$project": project},
    ]
    return {"results": aggregate_or_400(chunks, pipeline)}


@app.post("/search/chunks/hybrid-with-parents")
def search_chunks_hybrid_with_parents(req: HybridParentSearchRequest) -> dict[str, Any]:
    pipeline = [
        rank_fusion_stage(req),
        {"$limit": req.candidate_chunk_limit},
        {
            "$set": {
                "rank_fusion_score": {"$meta": "score"},
                **({"score_details": {"$meta": "scoreDetails"}} if req.score_details else {}),
            }
        },
        {"$sort": {"rank_fusion_score": -1}},
        {
            "$group": {
                "_id": "$parent_id",
                "tenant_id": {"$first": "$tenant_id"},
                "namespace_id": {"$first": "$namespace_id"},
                "best_score": {"$first": "$rank_fusion_score"},
                "matching_chunks": {
                    "$push": {
                        "_id": "$_id",
                        "chunk_id": "$chunk_id",
                        "chunk_index": "$chunk_index",
                        "text": "$text",
                        "metadata": "$metadata",
                        "score": "$rank_fusion_score",
                        **({"score_details": "$score_details"} if req.score_details else {}),
                    }
                },
            }
        },
        {"$set": {"matching_chunks": {"$slice": ["$matching_chunks", req.max_chunks_per_parent]}}},
        {"$sort": {"best_score": -1}},
        {"$limit": req.parent_limit},
        {
            "$lookup": {
                "from": "parents",
                "let": {"parentId": "$_id", "tenantId": "$tenant_id", "namespaceId": "$namespace_id"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$and": [
                                    {"$eq": ["$_id", "$$parentId"]},
                                    {"$eq": ["$tenant_id", "$$tenantId"]},
                                    {"$eq": ["$namespace_id", "$$namespaceId"]},
                                ]
                            }
                        }
                    },
                    {
                        "$project": {
                            "_id": 1,
                            "tenant_id": 1,
                            "namespace_id": 1,
                            "title": 1,
                            "url": 1,
                            "canonical_url": 1,
                            "text": 1,
                            "metadata": 1,
                        }
                    },
                ],
                "as": "parent",
            }
        },
        {"$unwind": "$parent"},
        {
            "$project": {
                "_id": 0,
                "parent_id": "$_id",
                "best_score": 1,
                "matching_chunks": 1,
                "parent": 1,
            }
        },
    ]
    return {"results": aggregate_or_400(chunks, pipeline)}


@app.post("/search/parents/lexical")
def search_parents_lexical(req: ParentLexicalSearchRequest) -> dict[str, Any]:
    pipeline = [
        {
            "$search": {
                "index": req.parent_search_index_name,
                "compound": {
                    "filter": [
                        {"equals": {"path": "tenant_id", "value": req.tenant_id}},
                        {"equals": {"path": "namespace_id", "value": req.namespace_id}},
                    ],
                    "should": [
                        {
                            "text": {
                                "path": "title",
                                "query": req.query,
                                "score": {"boost": {"value": 3}},
                            }
                        },
                        {"text": {"path": "text", "query": req.query}},
                        {
                            "text": {
                                "path": "url",
                                "query": req.query,
                                "score": {"boost": {"value": 0.5}},
                            }
                        },
                    ],
                    "minimumShouldMatch": 1,
                },
            }
        },
        {"$limit": req.limit},
        {
            "$project": {
                "_id": 1,
                "tenant_id": 1,
                "namespace_id": 1,
                "title": 1,
                "url": 1,
                "canonical_url": 1,
                "text": 1,
                "metadata": 1,
                "score": {"$meta": "searchScore"},
            }
        },
    ]
    return {"results": aggregate_or_400(parents, pipeline)}


@app.get("/parents/{parent_id}")
def get_parent(
    parent_id: str,
    tenant_id: str = Query(..., min_length=1),
    namespace_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    oid = parse_object_id(parent_id, "parent_id")
    doc = parents.find_one({"_id": oid, "tenant_id": tenant_id, "namespace_id": namespace_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Parent not found")
    return oid_to_str(doc)


@app.get("/parents/{parent_id}/chunks")
def get_parent_chunks(
    parent_id: str,
    tenant_id: str = Query(..., min_length=1),
    namespace_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    oid = parse_object_id(parent_id, "parent_id")
    result = list(
        chunks.find({"parent_id": oid, "tenant_id": tenant_id, "namespace_id": namespace_id}).sort("chunk_index", 1)
    )
    return {"results": oid_to_str(result)}


@app.delete("/parents/{parent_id}")
def delete_parent(
    parent_id: str,
    tenant_id: str = Query(..., min_length=1),
    namespace_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    oid = parse_object_id(parent_id, "parent_id")
    chunk_result = chunks.delete_many({"parent_id": oid, "tenant_id": tenant_id, "namespace_id": namespace_id})
    parent_result = parents.delete_one({"_id": oid, "tenant_id": tenant_id, "namespace_id": namespace_id})
    return {"parents_deleted": parent_result.deleted_count, "chunks_deleted": chunk_result.deleted_count}
