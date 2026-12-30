"""Content-addressed zlib payload blobs and transparent tool_result hydration.

Cold ``agent_events`` ``tool_result`` rows can offload their heavy JSON payload
to ``payload_blobs`` while keeping a compact SQL-compatible skeleton inline in
``agent_events.content_json``. Every SQL ``json_extract`` / ``json_type`` path
on ``tool_result`` continues to hit the inline skeleton with zero query changes:

* ``$.version``
* ``$.message.role``
* ``$.message.tool_call_id``
* ``$.message.tool_name``
* ``$.message.is_error``
* ``$.details.recovered`` (when boolean/int)
* ``$.details.watch_id`` (when scalar non-null)

Each blob stores the original UTF-8 bytes of ``content_json``, without even
changing key order or escaping, compressed with ``zlib``. Readers verify codec,
bounded decompressed size (zip-bomb guard), ``raw_bytes``, and ``sha256`` before returning the exact
hydrated JSON string, failing closed with ``PayloadBlobError`` on any missing
or damaged blob.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import zlib
from typing import Any, Callable, Mapping, NamedTuple, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from storage.models import payload_blobs

BLOB_REF_KEY = "content_blob_ref"
_BLOB_REF_NEEDLE = f'"{BLOB_REF_KEY}"'
SUPPORTED_CODEC = "zlib"
ZLIB_LEVEL = 6
# Leave room for the blob record, codec, timestamp and SHA-256 primary-key index.
MIN_SAVINGS_BYTES = 256
MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB zip-bomb guard
_BLOB_FETCH_BATCH_SIZE = 500
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class PayloadBlobError(ValueError):
    """A referenced payload blob is missing, malformed, unsupported, or corrupt."""


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _canonical_json(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def has_blob_ref(raw_or_dict: str | Mapping[str, Any] | None) -> bool:
    """Return True if ``raw_or_dict`` is a JSON object carrying a top-level ``content_blob_ref``."""
    if raw_or_dict is None:
        return False
    if isinstance(raw_or_dict, Mapping):
        return BLOB_REF_KEY in raw_or_dict
    if not isinstance(raw_or_dict, str) or _BLOB_REF_NEEDLE not in raw_or_dict:
        return False
    try:
        parsed = json.loads(raw_or_dict)
    except ValueError:
        return False
    return isinstance(parsed, dict) and BLOB_REF_KEY in parsed


def _extract_blob_ref(content_json: str) -> str | None:
    """Return validated 64-hex SHA-256 ref, or None for inline payloads; fail closed on bad refs."""
    if not content_json or _BLOB_REF_NEEDLE not in content_json:
        return None
    try:
        parsed = json.loads(content_json)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or BLOB_REF_KEY not in parsed:
        return None
    ref = parsed[BLOB_REF_KEY]
    if not isinstance(ref, str) or _SHA256_RE.fullmatch(ref) is None:
        raise PayloadBlobError(f"invalid {BLOB_REF_KEY!r} reference")
    return ref


def _inflate_blob(sha256: str, raw_bytes: int, blob_bytes: bytes) -> bytes:
    """Accept exactly one complete stream of the expected (already capped) size."""
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(blob_bytes, raw_bytes + 1)
    except zlib.error as exc:
        raise PayloadBlobError(f"corrupt zlib data in payload blob {sha256}: {exc}") from exc
    if len(raw) > raw_bytes or decompressor.unconsumed_tail:
        raise PayloadBlobError(f"payload blob {sha256} exceeds declared raw_bytes ({raw_bytes} bytes)")
    if not decompressor.eof or decompressor.unused_data:
        raise PayloadBlobError(f"incomplete or trailing zlib data in payload blob {sha256}")
    if len(raw) != raw_bytes:
        raise PayloadBlobError(
            f"payload blob {sha256} raw_bytes mismatch: expected {raw_bytes}, got {len(raw)}"
        )
    return raw


def _decode_blob(sha256: str, codec: Any, raw_bytes: Any, data: Any) -> str:
    """Verify codec, bounded zlib decompression, byte length, SHA-256, and JSON object shape."""
    if codec != SUPPORTED_CODEC:
        raise PayloadBlobError(f"unsupported payload blob codec: {codec!r}")
    if type(raw_bytes) is not int or raw_bytes < 0 or raw_bytes > MAX_DECOMPRESSED_BYTES:
        raise PayloadBlobError(f"invalid payload blob raw_bytes: {raw_bytes!r}")
    if isinstance(data, memoryview):
        blob_bytes = data.tobytes()
    elif isinstance(data, bytearray):
        blob_bytes = bytes(data)
    elif isinstance(data, bytes):
        blob_bytes = data
    else:
        raise PayloadBlobError(f"invalid payload blob data type: {type(data).__name__}")

    raw = _inflate_blob(sha256, raw_bytes, blob_bytes)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise PayloadBlobError(f"payload blob {sha256} SHA-256 mismatch")

    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PayloadBlobError(f"payload blob {sha256} is not valid UTF-8") from exc
    try:
        parsed = json.loads(decoded, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise PayloadBlobError(f"payload blob {sha256} is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise PayloadBlobError(f"payload blob {sha256} must contain a JSON object")
    if BLOB_REF_KEY in parsed:
        raise PayloadBlobError(f"payload blob {sha256} must not contain nested {BLOB_REF_KEY!r}")
    return decoded


def _fetch_blobs(
    conn: Connection | sqlite3.Connection, refs: Sequence[str]
) -> dict[str, tuple[Any, Any, Any]]:
    """Fetch ``{sha256: (codec, raw_bytes, data)}`` in bounded primary-key batches."""
    fetched: dict[str, tuple[Any, Any, Any]] = {}
    if isinstance(conn, sqlite3.Connection):
        for start in range(0, len(refs), _BLOB_FETCH_BATCH_SIZE):
            chunk = refs[start : start + _BLOB_FETCH_BATCH_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT sha256, codec, raw_bytes, data FROM payload_blobs WHERE sha256 IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                fetched[str(row[0])] = (row[1], row[2], row[3])
        return fetched

    for start in range(0, len(refs), _BLOB_FETCH_BATCH_SIZE):
        chunk = refs[start : start + _BLOB_FETCH_BATCH_SIZE]
        rows = conn.execute(
            select(
                payload_blobs.c.sha256,
                payload_blobs.c.codec,
                payload_blobs.c.raw_bytes,
                payload_blobs.c.data,
            ).where(payload_blobs.c.sha256.in_(chunk))
        ).all()
        for row in rows:
            fetched[str(row[0])] = (row[1], row[2], row[3])
    return fetched


def _build_tool_result_skeleton(obj: Mapping[str, Any], digest: str) -> dict[str, Any] | None:
    version = obj.get("version")
    if type(version) is not int or version != 1:
        return None
    message = obj.get("message")
    if not isinstance(message, dict) or message.get("role") != "tool_result":
        return None
    tool_call_id = message.get("tool_call_id")
    tool_name = message.get("tool_name")
    is_error = message.get("is_error")
    if not isinstance(tool_call_id, str) or not isinstance(tool_name, str) or type(is_error) is not bool:
        return None

    skeleton: dict[str, Any] = {
        "version": version,
        "message": {
            "role": "tool_result",
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "is_error": is_error,
        },
        BLOB_REF_KEY: digest,
    }
    details = obj.get("details")
    if isinstance(details, dict):
        skeleton_details: dict[str, Any] = {}
        if isinstance(details.get("recovered"), (bool, int)):
            skeleton_details["recovered"] = details["recovered"]
        if "watch_id" in details and details["watch_id"] is not None:
            if not isinstance(details["watch_id"], (str, int, float, bool)):
                return None
            skeleton_details["watch_id"] = details["watch_id"]
        if skeleton_details:
            skeleton["details"] = skeleton_details
    return skeleton


class PreparedToolResult(NamedTuple):
    skeleton: str
    digest: str
    raw: bytes
    compressed: bytes


def prepare_tool_result(content_json: str, *, interrupted: Callable[[], bool] | None = None) -> PreparedToolResult | None:
    """Do all parsing, hashing and compression before acquiring SQLite's writer."""
    if not isinstance(content_json, str) or not content_json:
        return None
    try:
        raw_data = content_json.encode("utf-8")
        if len(raw_data) > MAX_DECOMPRESSED_BYTES:
            return None
        parsed = json.loads(content_json, parse_constant=_reject_json_constant)
        if not isinstance(parsed, dict) or BLOB_REF_KEY in parsed:
            return None
        # Validate finite numbers and lone surrogates, but don't store the
        # reserialization: even the spelling of the original JSON must survive.
        _canonical_json(parsed).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None

    digest = hashlib.sha256(raw_data).hexdigest()
    skeleton = _build_tool_result_skeleton(parsed, digest)
    if skeleton is None:
        return None

    try:
        skeleton_json = _canonical_json(skeleton)
        skeleton_bytes = len(skeleton_json.encode("utf-8"))
    except (TypeError, ValueError):
        return None
    # A single result can be much larger than an ordinary batch. Don't
    # make shutdown wait through a whole multi-MiB deflate operation.
    chunk_size = 128 * 1024
    if interrupted is not None and len(raw_data) > chunk_size:
        encoder = zlib.compressobj(ZLIB_LEVEL)
        chunks = []
        for offset in range(0, len(raw_data), chunk_size):
            if interrupted():
                return None
            chunks.append(encoder.compress(raw_data[offset:offset + chunk_size]))
        compressed = b"".join([*chunks, encoder.flush()])
    else:
        compressed = zlib.compress(raw_data, level=ZLIB_LEVEL)
    # Verify the exact stream we'll insert (or compare on conflict), outside
    # the writer. A valid stream of the right length need not be the original.
    try:
        if _inflate_blob(digest, len(raw_data), compressed) != raw_data:
            return None
    except PayloadBlobError:
        return None
    if len(raw_data) - (skeleton_bytes + len(compressed)) < MIN_SAVINGS_BYTES:
        return None
    return PreparedToolResult(skeleton_json, digest, raw_data, compressed)


def compact_tool_result(
    conn: Connection | sqlite3.Connection,
    content_json: str | PreparedToolResult,
    *,
    created_at: str,
) -> tuple[str, str, int] | None:
    """Intern a shrinking result. Return (skeleton_json, sha256, saved_bytes)."""
    if not isinstance(created_at, str) or not created_at:
        raise ValueError("created_at must be a non-empty string")
    prepared = content_json if isinstance(content_json, PreparedToolResult) else prepare_tool_result(content_json)
    if prepared is None:
        return None
    skeleton_json, digest, raw_data, compressed = prepared
    raw_bytes = len(raw_data)
    stored_bytes = len(skeleton_json.encode("utf-8")) + len(compressed)

    if isinstance(conn, sqlite3.Connection):
        cursor = conn.execute(
            "INSERT INTO payload_blobs (sha256, codec, raw_bytes, data, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
            (digest, SUPPORTED_CODEC, raw_bytes, compressed, created_at),
        )
        inserted = cursor.rowcount
    else:
        result = conn.execute(
            sqlite_insert(payload_blobs)
            .values(
                sha256=digest,
                codec=SUPPORTED_CODEC,
                raw_bytes=raw_bytes,
                data=compressed,
                created_at=created_at,
            )
            .on_conflict_do_nothing(index_elements=["sha256"])
        )
        inserted = result.rowcount

    if inserted == 0:
        existing = _fetch_blobs(conn, [digest]).get(digest)
        if existing is None:
            raise PayloadBlobError(f"missing payload blob {digest} after conflict")
        # A byte-identical stream prepared here is already verified. Don't
        # inflate and parse it again under the writer on every duplicate.
        if type(existing[1]) is not int or existing != (SUPPORTED_CODEC, raw_bytes, compressed):
            stored_json = _decode_blob(digest, *existing)
            if stored_json.encode("utf-8") != raw_data:
                raise PayloadBlobError(f"payload blob {digest} content conflict")

    return skeleton_json, digest, raw_bytes - stored_bytes


def hydrate_tool_result_from_blob(
    content_json: str | None,
    codec: Any,
    raw_bytes: Any,
    data: Any,
) -> str | None:
    """Pure SQLite UDF helper: hydrate ``content_json`` from joined ``payload_blobs`` columns."""
    if not isinstance(content_json, str):
        return content_json
    ref = _extract_blob_ref(content_json)
    if ref is None:
        return content_json
    if codec is None or raw_bytes is None or data is None:
        raise PayloadBlobError(f"missing payload blob {ref}")
    return _decode_blob(ref, codec, raw_bytes, data)


def hydrate_tool_result(conn: Connection | sqlite3.Connection, content_json: str) -> str:
    """Hydrate one ``tool_result`` ``content_json`` string; zero-query fast-path when inline."""
    ref = _extract_blob_ref(content_json)
    if ref is None:
        return content_json
    row = _fetch_blobs(conn, [ref]).get(ref)
    if row is None:
        raise PayloadBlobError(f"missing payload blob {ref}")
    return _decode_blob(ref, row[0], row[1], row[2])


def hydrate_tool_result_batch(
    conn: Connection | sqlite3.Connection,
    content_jsons: Sequence[str],
) -> list[str]:
    """Hydrate a sequence of ``tool_result`` ``content_json`` strings in one batched lookup."""
    indexed_refs: dict[int, str] = {}
    for index, raw in enumerate(content_jsons):
        ref = _extract_blob_ref(raw)
        if ref is not None:
            indexed_refs[index] = ref
    if not indexed_refs:
        return list(content_jsons)

    unique_refs = list(dict.fromkeys(indexed_refs.values()))
    fetched = _fetch_blobs(conn, unique_refs)
    decoded_by_ref: dict[str, str] = {}
    for ref in unique_refs:
        row = fetched.get(ref)
        if row is None:
            raise PayloadBlobError(f"missing payload blob {ref}")
        decoded_by_ref[ref] = _decode_blob(ref, row[0], row[1], row[2])

    result = list(content_jsons)
    for index, ref in indexed_refs.items():
        result[index] = decoded_by_ref[ref]
    return result


def hydrate_event_rows(
    conn: Connection | sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    tool_result_only: bool = True,
    keep_damaged: bool = False,
) -> list[Mapping[str, Any]]:
    """Batch-hydrate ``content_json`` for ``tool_result`` rows with zero overhead when inline.

    ``keep_damaged``: a row whose blob is lost stays as it is stored, for a caller that judges each row by itself."""
    candidate_indices: list[int] = []
    candidate_jsons: list[str] = []
    for index, row in enumerate(rows):
        if tool_result_only and (row.get("event_type") != "tool_result" or row.get("visibility") != "context"):
            continue
        raw = row.get("content_json")
        if isinstance(raw, str) and _BLOB_REF_NEEDLE in raw:
            candidate_indices.append(index)
            candidate_jsons.append(raw)
    if not candidate_indices:
        return list(rows)

    try:
        hydrated_jsons = hydrate_tool_result_batch(conn, candidate_jsons)
    except PayloadBlobError:
        if not keep_damaged:
            raise
        hydrated_jsons = []
        for raw in candidate_jsons:
            try:
                hydrated_jsons.append(hydrate_tool_result(conn, raw))
            except PayloadBlobError:
                hydrated_jsons.append(raw)
    output = list(rows)
    for index, orig, hydrated in zip(candidate_indices, candidate_jsons, hydrated_jsons):
        if hydrated is not orig:
            output[index] = {**output[index], "content_json": hydrated}
    return output
