"""POST /v1/traces: the OTLP/HTTP trace endpoint."""

import sqlite3
import zlib
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from starlette.concurrency import run_in_threadpool

from ingest.config import IngestConfig
from ingest.otlp import DecodeError, UnsupportedContentType, decode, normalise
from ingest.store import ingest_spans


def make_router(conn: sqlite3.Connection, traces_dir: Path, cfg: IngestConfig) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/traces")
    async def export_traces(request: Request) -> Response:
        body = await _read_body(request, cfg.max_body_bytes)
        content_type = request.headers.get("content-type", "")
        try:
            req = decode(body, content_type)
        except UnsupportedContentType as exc:
            raise HTTPException(415, str(exc)) from exc
        except DecodeError as exc:
            raise HTTPException(400, str(exc)) from exc
        spans, rejected = normalise(req, cfg)
        rejected += await run_in_threadpool(ingest_spans, conn, traces_dir, spans, cfg)
        return _response(content_type, rejected)

    return router


async def _read_body(request: Request, limit: int) -> bytes:
    encoding = request.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise HTTPException(415, f"unsupported content encoding {encoding!r}")
    too_large = HTTPException(413, f"body over {limit} bytes")
    if int(request.headers.get("content-length") or 0) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():  # chunked requests have no Content-Length
        body += chunk
        if len(body) > limit:
            raise too_large
    if encoding == "identity":
        return bytes(body)
    inflater = zlib.decompressobj(wbits=31)  # gzip container
    try:
        data = inflater.decompress(bytes(body), limit + 1)  # cap the inflated size too
    except zlib.error as exc:
        raise HTTPException(400, f"invalid gzip body: {exc}") from exc
    if len(data) > limit:
        raise too_large
    if not inflater.eof:
        raise HTTPException(400, "truncated gzip body")
    return data


def _response(content_type: str, rejected: list[str]) -> Response:
    resp = ExportTraceServiceResponse()
    if rejected:
        resp.partial_success.rejected_spans = len(rejected)
        resp.partial_success.error_message = "; ".join(rejected[:5]) + (
            f"; and {len(rejected) - 5} more" if len(rejected) > 5 else "")
    if content_type.split(";")[0].strip().lower() == "application/json":
        return Response(json_format.MessageToJson(resp), media_type="application/json")
    return Response(resp.SerializeToString(), media_type="application/x-protobuf")
