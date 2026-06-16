#!/usr/bin/env python3
"""End-to-end functional benchmark for the MongoDB RAG FastAPI app.

Run from the repository root after configuring .env:

    python scripts/benchmark.py

The script imports the FastAPI app directly, uses TestClient to exercise the same
README/SPEC flows, waits briefly for asynchronous Atlas Search / Automated
Embedding indexing, prints latency metrics, and cleans up its test data.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

# Make `import app` work when this script is launched as scripts/benchmark.py.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402


MARKDOWN_DOCS = [
    (
        "encryption-at-rest",
        "Encryption at Rest",
        """# Encryption at Rest

Encryption at rest protects stored data by encrypting disks, database files, snapshots, and backups.

## Key Rotation

Key rotation replaces encryption keys on a schedule. Customer managed keys can be rotated every ninety days without re-encrypting every document.

## Threat Model

Encryption at rest reduces exposure if storage media, backups, or snapshots are accessed without authorization.""",
    ),
    (
        "network-security",
        "Network Security",
        """# Network Security

Network security controls traffic between application tiers using private endpoints, IP access lists, and TLS.

## TLS

Transport Layer Security encrypts data in transit. Certificates should be renewed before expiration.

## Firewalls

Firewall rules should be narrow and environment specific.""",
    ),
    (
        "backup-restore",
        "Backup and Restore",
        """# Backup and Restore

Backups provide point in time restore for operational recovery.

## Snapshots

Snapshots are retained according to the compliance policy. Backup data should also be encrypted at rest.

## Restore Testing

Teams should test restore procedures quarterly and document recovery time objectives.""",
    ),
    (
        "access-control",
        "Access Control",
        """# Access Control

Role based access control limits who can read, write, administer, and audit resources.

## Least Privilege

Users and applications should receive only the permissions required for their task.

## Auditing

Audit logs record authentication events, privilege changes, and administrative actions.""",
    ),
    (
        "incident-response",
        "Incident Response",
        """# Incident Response

Incident response defines how teams detect, triage, contain, and recover from security events.

## Containment

Containment may include revoking credentials, rotating keys, isolating hosts, or disabling compromised integrations.

## Postmortem

A blameless postmortem captures timeline, root cause, and corrective actions.""",
    ),
]


class BenchmarkFailure(RuntimeError):
    """Raised when a benchmark step does not meet its success condition."""


def ms_since(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def timed(metrics: list[tuple[str, float]], name: str, func: Callable[[], Any]) -> tuple[Any, float]:
    start = time.perf_counter()
    result = func()
    elapsed_ms = ms_since(start)
    metrics.append((name, elapsed_ms))
    return result, elapsed_ms


def assert_status(response: Any, expected_status: int, label: str) -> None:
    if response.status_code != expected_status:
        raise BenchmarkFailure(f"{label} expected HTTP {expected_status}, got {response.status_code}: {response.text}")


def poll_search(
    metrics: list[tuple[str, float]],
    client: TestClient,
    name: str,
    path: str,
    payload: dict[str, Any],
    attempts: int,
    sleep_seconds: float,
) -> tuple[Any, float, int]:
    """Poll a search endpoint until it returns at least one result."""
    last_response: Any | None = None
    last_elapsed = 0.0

    for attempt in range(1, attempts + 1):
        response, elapsed_ms = timed(metrics, name, lambda: client.post(path, json=payload))
        last_response = response
        last_elapsed = elapsed_ms

        if response.status_code == 200 and response.json().get("results"):
            return response, elapsed_ms, attempt

        print(f"{name} wait {attempt}/{attempts}: HTTP {response.status_code}, {elapsed_ms:.1f} ms, {response.text[:220]}")
        if attempt < attempts:
            time.sleep(sleep_seconds)

    body = last_response.text if last_response is not None else "no response"
    raise BenchmarkFailure(f"{name} returned no results after {attempts} attempts. Last response: {body}")


def print_metrics(metrics: list[tuple[str, float]]) -> None:
    print("\nLatency metrics, milliseconds:")
    grouped: dict[str, list[float]] = {}
    for name, elapsed_ms in metrics:
        grouped.setdefault(name, []).append(elapsed_ms)

    print(f"{'Operation':<35} {'Count':>5} {'Min':>10} {'Median':>10} {'Max':>10}")
    print("-" * 75)
    for name, values in grouped.items():
        print(
            f"{name:<35} {len(values):>5} "
            f"{min(values):>10.1f} {statistics.median(values):>10.1f} {max(values):>10.1f}"
        )


def print_search_indexes() -> None:
    print("\nAtlas Search / Vector Search indexes:")
    for collection_name, collection in [("chunks", app.chunks), ("parents", app.parents)]:
        print(f"\n{collection_name}:")
        for index in collection.list_search_indexes():
            print(
                f"- {index.get('name')} | type={index.get('type')} | "
                f"status={index.get('status')} | queryable={index.get('queryable')}"
            )


def run_benchmark(args: argparse.Namespace) -> None:
    metrics: list[tuple[str, float]] = []
    tenant = args.tenant_id or f"tenant_benchmark_{uuid.uuid4().hex[:8]}"
    namespace = args.namespace_id
    base_url = f"https://example.test/{tenant}"
    parent_ids: list[str] = []

    print(f"Database: {app.settings.db_name}")
    print(f"Tenant:   {tenant}")
    print(f"Namespace:{namespace}")

    startup_start = time.perf_counter()
    with TestClient(app.app) as client:
        startup_elapsed_ms = ms_since(startup_start)
        print(f"\nStartup completed in {startup_elapsed_ms:.1f} ms")

        try:
            response, elapsed_ms = timed(metrics, "health", lambda: client.get("/health"))
            assert_status(response, 200, "health")
            print(f"health: HTTP {response.status_code}, {elapsed_ms:.1f} ms, {response.json()}")

            print_search_indexes()

            for slug, title, markdown in MARKDOWN_DOCS:
                payload = {
                    "tenant_id": tenant,
                    "namespace_id": namespace,
                    "url": f"{base_url}/{slug}",
                    "title": title,
                    "markdown": markdown,
                    "metadata": {"benchmark_run": tenant, "topic": slug},
                    "chunk_size": args.chunk_size,
                    "chunk_overlap": args.chunk_overlap,
                    "replace_existing": True,
                }
                response, elapsed_ms = timed(
                    metrics,
                    "ingest/markdown",
                    lambda payload=payload: client.post("/ingest/markdown", json=payload),
                )
                assert_status(response, 201, f"ingest {slug}")
                body = response.json()
                parent_ids.append(body["parent_id"])
                print(
                    f"ingest {slug}: HTTP {response.status_code}, {elapsed_ms:.1f} ms, "
                    f"parent_id={body['parent_id']}, chunks={body['chunks_inserted']}"
                )

            first_parent_id = parent_ids[0]
            response, elapsed_ms = timed(
                metrics,
                "get_parent",
                lambda: client.get(
                    f"/parents/{first_parent_id}",
                    params={"tenant_id": tenant, "namespace_id": namespace},
                ),
            )
            assert_status(response, 200, "get_parent")
            print(f"get_parent: HTTP {response.status_code}, {elapsed_ms:.1f} ms, title={response.json().get('title')}")

            response, elapsed_ms = timed(
                metrics,
                "get_parent_chunks",
                lambda: client.get(
                    f"/parents/{first_parent_id}/chunks",
                    params={"tenant_id": tenant, "namespace_id": namespace},
                ),
            )
            assert_status(response, 200, "get_parent_chunks")
            chunks = response.json().get("results", [])
            if not chunks:
                raise BenchmarkFailure("get_parent_chunks returned no chunks")
            print(f"get_parent_chunks: HTTP {response.status_code}, {elapsed_ms:.1f} ms, chunks={len(chunks)}")

            parent_lexical_payload = {
                "tenant_id": tenant,
                "namespace_id": namespace,
                "query": "key rotation encryption at rest",
                "limit": 5,
            }
            response, elapsed_ms, attempts = poll_search(
                metrics,
                client,
                "search/parents/lexical",
                "/search/parents/lexical",
                parent_lexical_payload,
                args.search_poll_attempts,
                args.search_poll_interval,
            )
            top = response.json()["results"][0]
            print(
                f"parent lexical: HTTP {response.status_code}, {elapsed_ms:.1f} ms, attempts={attempts}, "
                f"top={top.get('title')}, results={len(response.json()['results'])}"
            )

            vector_payload = {
                "tenant_id": tenant,
                "namespace_id": namespace,
                "query": "rotating encryption keys at rest",
                "limit": 5,
                "num_candidates": 50,
            }
            response, elapsed_ms, attempts = poll_search(
                metrics,
                client,
                "search/chunks/vector",
                "/search/chunks/vector",
                vector_payload,
                args.vector_poll_attempts,
                args.search_poll_interval,
            )
            top = response.json()["results"][0]
            print(
                f"vector: HTTP {response.status_code}, {elapsed_ms:.1f} ms, attempts={attempts}, "
                f"top={top.get('metadata', {}).get('title')}, results={len(response.json()['results'])}"
            )

            hybrid_payload = {
                "tenant_id": tenant,
                "namespace_id": namespace,
                "query": "rotating encryption keys at rest",
                "limit": 5,
                "vector_limit": 10,
                "lexical_limit": 10,
                "num_candidates": 50,
            }
            response, elapsed_ms = timed(
                metrics,
                "search/chunks/hybrid",
                lambda: client.post("/search/chunks/hybrid", json=hybrid_payload),
            )
            assert_status(response, 200, "search/chunks/hybrid")
            if not response.json().get("results"):
                raise BenchmarkFailure("search/chunks/hybrid returned no results")
            top = response.json()["results"][0]
            print(
                f"hybrid: HTTP {response.status_code}, {elapsed_ms:.1f} ms, "
                f"top={top.get('metadata', {}).get('title')}, results={len(response.json()['results'])}"
            )

            hybrid_parent_payload = {
                **hybrid_payload,
                "parent_limit": 3,
                "candidate_chunk_limit": 10,
                "max_chunks_per_parent": 2,
            }
            response, elapsed_ms = timed(
                metrics,
                "search/chunks/hybrid-with-parents",
                lambda: client.post("/search/chunks/hybrid-with-parents", json=hybrid_parent_payload),
            )
            assert_status(response, 200, "search/chunks/hybrid-with-parents")
            if not response.json().get("results"):
                raise BenchmarkFailure("search/chunks/hybrid-with-parents returned no results")
            top = response.json()["results"][0]
            print(
                f"hybrid-with-parents: HTTP {response.status_code}, {elapsed_ms:.1f} ms, "
                f"top={top.get('parent', {}).get('title')}, results={len(response.json()['results'])}"
            )

            response, elapsed_ms = timed(
                metrics,
                "delete_parent",
                lambda: client.delete(
                    f"/parents/{first_parent_id}",
                    params={"tenant_id": tenant, "namespace_id": namespace},
                ),
            )
            assert_status(response, 200, "delete_parent")
            print(f"delete_parent: HTTP {response.status_code}, {elapsed_ms:.1f} ms, {response.json()}")

        finally:
            if args.cleanup:
                deleted_chunks = app.chunks.delete_many({"tenant_id": tenant, "namespace_id": namespace}).deleted_count
                deleted_parents = app.parents.delete_many({"tenant_id": tenant, "namespace_id": namespace}).deleted_count
                print(f"cleanup remaining: parents={deleted_parents}, chunks={deleted_chunks}")
            else:
                print("cleanup skipped")

    print_metrics(metrics)
    print("\nBenchmark completed successfully.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run an end-to-end benchmark against the MongoDB RAG app.")
    parser.add_argument("--tenant-id", default=None, help="Tenant id to use. Defaults to a random benchmark tenant.")
    parser.add_argument("--namespace-id", default="kb_benchmark", help="Namespace id to use. Default: kb_benchmark")
    parser.add_argument("--chunk-size", type=int, default=300, help="Markdown chunk size used for benchmark ingest.")
    parser.add_argument("--chunk-overlap", type=int, default=50, help="Markdown chunk overlap used for benchmark ingest.")
    parser.add_argument("--search-poll-attempts", type=int, default=18, help="Attempts for lexical search indexing polling.")
    parser.add_argument("--vector-poll-attempts", type=int, default=60, help="Attempts for vector/auto-embedding polling.")
    parser.add_argument("--search-poll-interval", type=float, default=5.0, help="Seconds between search polling attempts.")
    parser.add_argument("--no-cleanup", action="store_false", dest="cleanup", help="Leave benchmark docs in MongoDB.")
    parser.set_defaults(cleanup=True)
    return parser.parse_args()


def main() -> int:
    try:
        run_benchmark(parse_args())
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"\nBenchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
