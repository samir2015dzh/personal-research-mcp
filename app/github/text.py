"""Byte-level helpers shared by github_read_file and github_get_wiki:
binary / LFS-pointer detection, decoding, and line-range chunking that never
truncates silently (plan-original 5.7, 5.9)."""

from __future__ import annotations

import codecs
import mimetypes
import re
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_BYTES = 100_000
MAX_BYTES_CAP = 1_000_000
BINARY_SNIFF_BYTES = 8000
LFS_PREFIX = b"version https://git-lfs.github.com/spec/v1"
_LFS_OID = re.compile(rb"^oid sha256:([0-9a-f]{64})$", re.M)
_LFS_SIZE = re.compile(rb"^size (\d+)$", re.M)


class ChunkError(ValueError):
    pass


def lfs_pointer(data: bytes) -> dict[str, Any] | None:
    """Git LFS pointer files are tiny text stubs; report them, never fetch the object."""
    if len(data) > 1024 or not data.startswith(LFS_PREFIX):
        return None
    oid = _LFS_OID.search(data)
    size = _LFS_SIZE.search(data)
    return {
        "oid": f"sha256:{oid.group(1).decode()}" if oid else None,
        "size": int(size.group(1)) if size else None,
    }


def looks_binary(data: bytes) -> bool:
    head = data[:BINARY_SNIFF_BYTES]
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return False
    return b"\x00" in head


def guess_type(path: str) -> str | None:
    return mimetypes.guess_type(path, strict=False)[0]


def decode(data: bytes) -> tuple[str | None, str | None]:
    """(text, encoding). text is None when no encoding fits."""
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data[len(codecs.BOM_UTF8):].decode("utf-8", errors="strict"), "utf-8-sig"
        except UnicodeDecodeError:
            pass  # a BOM in front of bytes that are not UTF-8: fall through to detection
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            return None, None
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes  # via trafilatura
    except ImportError:  # pragma: no cover
        return None, None
    best = from_bytes(data).best()
    if best is None or best.encoding is None:
        return None, None
    try:
        return data.decode(best.encoding), best.encoding
    except (UnicodeDecodeError, LookupError):
        return None, None


@dataclass
class Chunk:
    content: str
    start_line: int
    end_line: int
    total_lines: int
    truncated: bool
    next_start_line: int | None
    partial_line: bool

    def as_dict(self) -> dict[str, Any]:
        out = {
            "start_line": self.start_line,
            "end_line": self.end_line,
            "total_lines": self.total_lines,
            "truncated": self.truncated,
            "next_start_line": self.next_start_line,
            "content": self.content,
        }
        if self.partial_line:
            out["partial_line"] = True
        return out


def clamp_max_bytes(max_bytes: int | None) -> int:
    if max_bytes is None:
        return DEFAULT_MAX_BYTES
    if max_bytes < 1:
        raise ChunkError("max_bytes must be positive")
    return min(max_bytes, MAX_BYTES_CAP)


def chunk_lines(text: str, start_line: int | None, end_line: int | None, max_bytes: int | None) -> Chunk:
    """Lines [start_line, end_line] (1-based, inclusive) within max_bytes UTF-8 bytes.

    Stops at a line boundary and reports truncated + next_start_line. A single
    line longer than the budget is cut and flagged partial_line (raise
    max_bytes, up to MAX_BYTES_CAP, to get it whole).
    """
    budget = clamp_max_bytes(max_bytes)
    # Lines end at "\n" only, as git, GitHub's #L anchors and patch hunks count them.
    # str.splitlines() also breaks on form feed, U+2028 and friends, which shifted
    # every line number after the first such character.
    lines = text.split("\n")
    lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    total = len(lines)
    start = 1 if start_line is None else start_line
    if start < 1:
        raise ChunkError("start_line must be >= 1")
    if total == 0:
        if start != 1:
            raise ChunkError("start_line is beyond the end of the file (it is empty)")
        return Chunk("", 0, 0, 0, False, None, False)
    if start > total:
        raise ChunkError(f"start_line {start} is beyond the end of the file ({total} lines)")
    end = total if end_line is None else end_line
    if end < start:
        raise ChunkError("end_line must be >= start_line")
    end = min(end, total)
    out: list[str] = []
    used = 0
    last = start - 1
    partial = False
    for i in range(start - 1, end):
        size = len(lines[i].encode("utf-8"))
        if used + size > budget:
            if not out:  # one line alone is over budget: cut it, say so
                out.append(lines[i].encode("utf-8")[:budget].decode("utf-8", errors="ignore"))
                last = i + 1
                partial = True
            break
        out.append(lines[i])
        used += size
        last = i + 1
    truncated = partial or last < end
    next_start = last + 1 if last < end else None
    return Chunk("".join(out), start, last, total, truncated, next_start, partial)
