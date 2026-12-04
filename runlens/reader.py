"""Bytes -> lines in bounded memory, with incremental SHA-256 over the raw input.

Only one line (capped at ``max_line_bytes``) plus one chunk is held at a time.
Longer lines are skipped up to the next newline; their first 4 KiB are kept
only to sniff the record type for the issue report.
"""
from __future__ import annotations

import codecs
import hashlib
import re
from dataclasses import dataclass
from typing import BinaryIO, Iterator

DEFAULT_CHUNK_SIZE = 1 << 16
DEFAULT_MAX_LINE_BYTES = 8 << 20
SNIFF_BYTES = 4096
_SNIFF = re.compile(rb'^\s*\{\s*"type"\s*:\s*"([a-z_]{1,32})"')
_BOM8 = b"\xef\xbb\xbf"
_UTF16_ERRORS = "runlens.utf16-mark"


def _mark_utf16_error(exc: UnicodeError) -> tuple[str, int]:
    """Replace an undecodable UTF-16 code unit with a lone surrogate. A valid UTF-16 stream
    never decodes to one, and it is re-encoded (surrogatepass) as bytes that are invalid
    UTF-8, so the line is reported as ``invalid_utf8`` and decoded with U+FFFD like any
    other damaged line instead of being repaired silently."""
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    return "\udcfd", exc.end


codecs.register_error(_UTF16_ERRORS, _mark_utf16_error)


@dataclass(frozen=True, slots=True)
class RawLine:
    line_no: int
    data: bytes | None  # None: the line exceeded max_line_bytes and was skipped
    terminated: bool  # ended with "\n" (False only for the last line)
    bom: bool  # a UTF-8 BOM was stripped from the start of this (non-first) line
    sniffed_type: str | None  # only for oversize lines


class LineReader:
    """Iterate ``RawLine`` objects from a binary stream; ``sha256`` is valid after exhaustion."""

    def __init__(self, stream: BinaryIO, *, max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
                 chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        if max_line_bytes < 1 or chunk_size < 1:
            raise ValueError("max_line_bytes and chunk_size must be positive")
        self._stream = stream
        self._max = max_line_bytes
        self._chunk = chunk_size
        self._hash = hashlib.sha256()
        self.byte_size = 0
        self.encoding = "utf-8"
        self.line_count = 0
        # UTF-16 input ended inside a code unit or surrogate pair; the partial bytes were dropped.
        self.truncated_encoding = False

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def __iter__(self) -> Iterator[RawLine]:
        return self._lines(self._utf8_chunks())

    def _raw_chunks(self) -> Iterator[bytes]:
        read = getattr(self._stream, "read1", None) or self._stream.read
        while True:
            chunk = read(self._chunk)
            if not chunk:
                return
            self._hash.update(chunk)
            self.byte_size += len(chunk)
            yield bytes(chunk)

    def _utf8_chunks(self) -> Iterator[bytes]:
        """Detect the encoding from the first bytes and yield UTF-8 chunks."""
        head = b""
        decoder = None
        for chunk in self._raw_chunks():
            if decoder is not None:
                yield decoder.decode(chunk).encode("utf-8", "surrogatepass")
                continue
            if head is not None:
                head += chunk
                if len(head) < 3:
                    continue
                chunk, head = head, None
                if chunk.startswith((b"\xff\xfe", b"\xfe\xff")):
                    self.encoding = "utf-16-le" if chunk[0] == 0xFF else "utf-16-be"
                    decoder = codecs.getincrementaldecoder("utf-16")(_UTF16_ERRORS)
                    yield decoder.decode(chunk).encode("utf-8", "surrogatepass")
                    continue
                if chunk.startswith(_BOM8):
                    self.encoding = "utf-8-sig"
                    chunk = chunk[3:]
            yield chunk
        if head:  # input shorter than 3 bytes
            yield head
        # A cut inside the last code unit (odd length) or surrogate pair leaves bytes in the
        # decoder. They are dropped rather than decoded as U+FFFD, which would otherwise be
        # glued onto the last line and make a complete final record unparseable.
        if decoder is not None and decoder.getstate()[0]:
            self.truncated_encoding = True

    def _lines(self, chunks: Iterator[bytes]) -> Iterator[RawLine]:
        buf = bytearray()
        over = False
        sniff = b""
        line_no = 0
        # One extra byte is buffered because a trailing "\r" (CRLF) does not count toward the
        # limit; _make applies the exact limit, so LF and CRLF copies skip the same lines.
        limit = self._max + 1
        for chunk in chunks:
            start = 0
            while True:
                nl = chunk.find(b"\n", start)
                end = len(chunk) if nl < 0 else nl
                if not over:
                    if len(buf) + (end - start) > limit:
                        over = True
                        sniff = (bytes(buf[:SNIFF_BYTES]) + chunk[start:start + SNIFF_BYTES])[:SNIFF_BYTES]
                        buf = bytearray()
                    else:
                        buf += chunk[start:end]
                if nl < 0:
                    break
                line_no += 1
                yield self._make(line_no, buf, over, sniff, True)
                buf, over, sniff = bytearray(), False, b""
                start = nl + 1
        if buf or over:
            line_no += 1
            yield self._make(line_no, buf, over, sniff, False)
        self.line_count = line_no

    def _make(self, line_no: int, buf: bytearray, over: bool, sniff: bytes, terminated: bool) -> RawLine:
        data = b""
        if not over:
            data = bytes(buf)
            if data.endswith(b"\r"):
                data = data[:-1]
            if len(data) > self._max:
                over, sniff = True, data[:SNIFF_BYTES]
        if over:
            if sniff.startswith(_BOM8):
                sniff = sniff[3:]
            m = _SNIFF.match(sniff)
            return RawLine(line_no, None, terminated, False, m.group(1).decode("ascii") if m else None)
        bom = data.startswith(_BOM8)
        if bom:
            data = data[3:]
        return RawLine(line_no, data, terminated, bom, None)
