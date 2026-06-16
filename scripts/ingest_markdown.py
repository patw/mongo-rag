#!/usr/bin/env python3
"""Ingest a Markdown document from the command line.

This script calls the running FastAPI service's /ingest/markdown endpoint.

Examples:

    python scripts/ingest_markdown.py docs/example.md \
      --tenant-id tenant_acme \
      --namespace-id kb_public \
      --url https://docs.example.com/example

    python scripts/ingest_markdown.py README.md \
      --tenant-id local \
      --namespace-id readme \
      --url file://README.md \
      --title "Project README" \
      --metadata '{"source":"cli"}'
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def derive_title(markdown: str, fallback: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped.removeprefix("# ").strip()
            if title:
                return title
    return fallback


def read_metadata(raw_metadata: str | None, metadata_file: str | None) -> dict[str, Any]:
    if raw_metadata and metadata_file:
        raise ValueError("Use only one of --metadata or --metadata-file")

    if metadata_file:
        with Path(metadata_file).expanduser().open("r", encoding="utf-8") as fh:
            value = json.load(fh)
    elif raw_metadata:
        value = json.loads(raw_metadata)
    else:
        return {}

    if not isinstance(value, dict):
        raise ValueError("metadata must be a JSON object")
    return value


def post_json(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "mongo-rag-ingest-cli/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - user-configured local/API URL
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingest a Markdown file through the MongoDB RAG API.")
    parser.add_argument("markdown_file", help="Path to the Markdown file to ingest")
    parser.add_argument("--api-url", default="http://localhost:8000", help="Base API URL. Default: http://localhost:8000")
    parser.add_argument("--tenant-id", required=True, help="Tenant id")
    parser.add_argument("--namespace-id", required=True, help="Namespace id")
    parser.add_argument("--url", dest="source_url", help="Source URL to store. Default: file://<absolute path>")
    parser.add_argument("--canonical-url", default=None, help="Canonical source URL")
    parser.add_argument("--title", default=None, help="Document title. Default: first '# ' heading or filename")
    parser.add_argument("--source-type", default="markdown", help="Source type stored with the parent document")
    parser.add_argument("--metadata", default=None, help="JSON object metadata, e.g. '{\"product\":\"docs\"}'")
    parser.add_argument("--metadata-file", default=None, help="Path to a JSON file containing metadata object")
    parser.add_argument("--chunk-size", type=int, default=1200, help="Chunk size. Default: 1200")
    parser.add_argument("--chunk-overlap", type=int, default=150, help="Chunk overlap. Default: 150")
    parser.add_argument(
        "--replace-existing",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Replace existing chunks for the same tenant/namespace/url. Default: true",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP timeout in seconds. Default: 60")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON response")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    markdown_path = Path(args.markdown_file).expanduser().resolve()

    if not markdown_path.exists():
        print(f"ERROR: Markdown file not found: {markdown_path}", file=sys.stderr)
        return 1
    if not markdown_path.is_file():
        print(f"ERROR: Markdown path is not a file: {markdown_path}", file=sys.stderr)
        return 1

    guessed_type, _ = mimetypes.guess_type(markdown_path.name)
    if markdown_path.suffix.lower() not in {".md", ".markdown", ".mdown", ".mkd"} and guessed_type != "text/markdown":
        print(f"WARNING: {markdown_path.name} does not look like a Markdown file", file=sys.stderr)

    try:
        markdown = markdown_path.read_text(encoding="utf-8")
        metadata = read_metadata(args.metadata, args.metadata_file)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    source_url = args.source_url or markdown_path.as_uri()
    title = args.title or derive_title(markdown, markdown_path.stem)

    payload = {
        "tenant_id": args.tenant_id,
        "namespace_id": args.namespace_id,
        "markdown": markdown,
        "url": source_url,
        "canonical_url": args.canonical_url,
        "title": title,
        "source_type": args.source_type,
        "metadata": metadata,
        "chunk_size": args.chunk_size,
        "chunk_overlap": args.chunk_overlap,
        "replace_existing": args.replace_existing,
    }

    # Avoid sending explicit null canonical_url if the user did not provide it.
    if payload["canonical_url"] is None:
        del payload["canonical_url"]

    endpoint = args.api_url.rstrip("/") + "/ingest/markdown"
    status, response_text = post_json(endpoint, payload, args.timeout)

    if args.pretty:
        try:
            print(json.dumps(json.loads(response_text), indent=2, sort_keys=True))
        except json.JSONDecodeError:
            print(response_text)
    else:
        print(response_text)

    if status < 200 or status >= 300:
        print(f"ERROR: ingest failed with HTTP {status}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
