"""Bounded transcript projection for records too large for the json.loads fast path.

Only the selected analytics fields survive a large record. The rest is still
syntax-checked, including strings and nested containers, before a record can
affect usage or an incremental offset. Memory scales with the read buffer,
nesting depth and retained metadata, rather than discarded transcript text.

Projection specs are dicts of selected fields, single-element lists of
selected array items, SCALAR for metadata values, or Prompt for capped
display titles. Unselected values are validated without materializing them.
"""
from __future__ import annotations

import codecs
import json
import re
from dataclasses import dataclass

FAST_LIMIT = 64 * 1024
CHUNK = 8 * 1024
SCALAR = True
BLANK = object()
_STRING = re.compile(r'(?:[^"\\\x00-\x1f]+|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*')
_SPACE = re.compile(r'[ \t\r\n]*')
_DIGITS = re.compile(r'[0-9]+')


@dataclass(frozen=True)
class Prompt:
    """Summarize a user content string or the first eligible text block."""
    cap: int
    typed_blocks: bool


@dataclass(frozen=True)
class TextPrefix:
    cap: int


@dataclass
class PromptText:
    """A stripped title prefix, plus the original string's truthiness."""
    text: str
    nonempty: bool

    def __bool__(self):
        return self.nonempty


def title_text(value, cap):
    if isinstance(value, PromptText):
        return value.text
    return value.strip()[:cap] if isinstance(value, str) else None


class _Invalid(ValueError):
    pass


class _Reader:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.buf = ""
        self.pos = 0

    def _fill(self, need=1):
        while len(self.buf) - self.pos < need:
            chunk = next(self.chunks, None)
            if chunk is None:
                break
            self.buf = self.buf[self.pos:] + chunk
            self.pos = 0

    def _peek(self):
        self._fill()
        return self.buf[self.pos:self.pos + 1]

    def _space(self):
        while self._peek():
            self.pos = _SPACE.match(self.buf, self.pos).end()
            if self.pos < len(self.buf):
                break

    def _take(self, char):
        if self._peek() != char:
            raise _Invalid()
        self.pos += 1
        self._space()

    def _string_parts(self):
        """Yield validated raw string fragments, each ending at an escape boundary."""
        self.pos += 1  # opening quote
        while True:
            # A Unicode escape can straddle a chunk boundary.
            self._fill(6)
            if not self._peek():
                raise _Invalid()
            start = self.pos
            end = _STRING.match(self.buf, start).end()
            if end > start:
                self.pos = end
                yield self.buf[start:end]
                continue
            if self._peek() == '"':
                self.pos += 1
                return
            raise _Invalid()

    def _string(self, spec, key_limit=None):
        parts = self._string_parts()
        if spec is None:
            for _ in parts:
                pass
            return None
        # Decode bounded fragments. A high surrogate escape at a fragment
        # boundary needs the following low surrogate, as in json.loads.
        pending = ""
        text = ""
        nonempty = False
        beyond = False
        for raw in parts:
            # Re-encode the pending high surrogate so the standard decoder
            # combines an adjacent escaped low surrogate itself.
            escaped = json.dumps(pending)[1:-1] if pending else ""
            piece = json.loads('"' + escaped + raw + '"')
            pending = ""
            if piece and 0xD800 <= ord(piece[-1]) <= 0xDBFF:
                pending, piece = piece[-1], piece[:-1]
            nonempty |= bool(piece)
            if isinstance(spec, (Prompt, TextPrefix)):
                if not text:
                    piece = piece.lstrip()
                room = spec.cap - len(text)
                beyond |= bool(piece[room:].strip())
                text += piece[:room]
            elif key_limit is not None:
                text = (text + piece)[:key_limit + 1]
            else:
                text += piece
        if isinstance(spec, (Prompt, TextPrefix)):
            nonempty |= bool(pending)
            if pending:
                if len(text) < spec.cap:
                    text += pending
                else:
                    beyond = True
            return PromptText(text if beyond else text.rstrip(), nonempty)
        return text + pending

    def _atom(self, spec):
        # Python's decoder also accepts these nonstandard constants.
        first = self._peek()
        self._fill(9)
        for literal in ("null", "true", "false", "NaN", "Infinity", "-Infinity"):
            if self.buf.startswith(literal, self.pos):
                self.pos += len(literal)
                return json.loads(literal) if spec is not None else None
        parts = []

        def take(char):
            if spec is not None:
                parts.append(char)
            self.pos += 1

        def digits():
            found = False
            while self._peek():
                end = _DIGITS.match(self.buf, self.pos)
                if end is None:
                    break
                found = True
                if spec is not None:
                    parts.append(end[0])
                self.pos = end.end()
            if not found:
                raise _Invalid()

        if first == "-":
            take("-")
        if self._peek() == "0":
            take("0")
        else:
            digits()
        if self._peek() == ".":
            take(".")
            digits()
        if self._peek() in ("e", "E"):
            take(self._peek())
            if self._peek() in ("+", "-"):
                take(self._peek())
            digits()
        return json.loads("".join(parts)) if spec is not None else None

    def _key(self, limit=None):
        if self._peek() != '"':
            raise _Invalid()
        key = self._string(None if limit is None else SCALAR, key_limit=limit)
        self._space()
        self._take(":")
        return key

    def _skip(self):
        """Validate an unwanted subtree using only its container stack."""
        stack = []
        while True:
            char = self._peek()
            if char in ("{", "["):
                end = "}" if char == "{" else "]"
                self._take(char)
                if self._peek() != end:
                    stack.append(end)
                    if end == "}":
                        self._key()
                    continue
                self._take(end)
            elif char == '"':
                self._string(None)
                self._space()
            else:
                self._atom(None)
                self._space()
            while stack and self._peek() == stack[-1]:
                self._take(stack.pop())
            if not stack:
                return
            self._take(",")
            if stack[-1] == "}":
                self._key()

    def _object(self, spec):
        result = {}
        fields = spec if isinstance(spec, dict) else {}
        limit = max(map(len, fields), default=0)
        self._take("{")
        if self._peek() != "}":
            while True:
                key = self._key(limit if fields else None)
                value = self.value(fields.get(key))
                # Preserve truthiness (e.g. Codex's nonempty info object
                # without total_token_usage replaces the prior info).
                result[key if key in fields else None] = value
                if self._peek() != ",":
                    break
                self._take(",")
        self._take("}")
        return result

    def _array(self, spec):
        result = []
        self._take("[")
        if self._peek() != "]":
            while True:
                if isinstance(spec, Prompt) and not result:
                    block = self.value({"type": SCALAR, "text": TextPrefix(spec.cap)})
                    if isinstance(block, dict) and (
                        block.get("type") == "text" if spec.typed_blocks else block.get("text")
                    ):
                        result.append(block)
                elif isinstance(spec, list):
                    result.append(self.value(spec[0]))
                else:
                    self.value(None)
                    if not result and not isinstance(spec, Prompt):
                        result.append(None)  # preserve nonempty array truthiness
                if self._peek() != ",":
                    break
                self._take(",")
        self._take("]")
        return result

    def value(self, spec):
        if spec is None:
            self._skip()
            return None
        char = self._peek()
        if char == '"':
            value = self._string(spec if spec is SCALAR or isinstance(spec, (Prompt, TextPrefix)) else None)
        elif char == "{":
            value = self._object(spec)
        elif char == "[":
            value = self._array(spec)
        else:
            value = self._atom(spec)
        self._space()
        return value

    def document(self, spec):
        self._space()
        if not self._peek():
            return BLANK
        value = self.value(spec)
        if self._peek():
            raise _Invalid()
        return value


def _text_chunks(raw_chunks):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    for raw in raw_chunks:
        yield decoder.decode(raw)
    yield decoder.decode(b"", final=True)


def _large(raw_chunks, spec):
    chunks = iter(_text_chunks(raw_chunks))
    nonblank = False

    def observed():
        nonlocal nonblank
        for chunk in chunks:
            nonblank = nonblank or bool(chunk.strip())
            yield chunk

    stream = observed()
    try:
        return _Reader(stream).document(spec)
    except (_Invalid, json.JSONDecodeError):
        # Even a malformed oversized line must be drained before the next
        # record. No projected fields escape before validation succeeds.
        for _ in stream:
            pass
        return None if nonblank else BLANK


def _small(raw):
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None if text.strip() else BLANK


def records(fh, spec, offset=0):
    """Yield (object or invalid/blank marker, byte offset, newline present)."""
    while raw := fh.readline(FAST_LIMIT):
        offset += len(raw)
        terminated = raw.endswith(b"\n")
        if terminated or len(raw) < FAST_LIMIT:
            value = _small(raw)
        else:
            def chunks():
                nonlocal terminated, offset
                for start in range(0, len(raw), CHUNK):
                    yield raw[start:start + CHUNK]
                while part := fh.readline(CHUNK):
                    offset += len(part)
                    terminated = part.endswith(b"\n")
                    yield part
                    if terminated:
                        break
            value = _large(chunks(), spec)
        yield value, offset, terminated


def document(fh, spec):
    """Read one JSON document, including pretty-printed metadata."""
    raw = fh.read(FAST_LIMIT)
    if len(raw) < FAST_LIMIT:
        return _small(raw)

    def chunks():
        for start in range(0, len(raw), CHUNK):
            yield raw[start:start + CHUNK]
        while part := fh.read(CHUNK):
            yield part

    return _large(chunks(), spec)
