"""Keep oversized tool output out of the conversation, without losing it.

dsh's `spill` family does exactly this and the numbers here justify copying it:
in the frozen review batch, 83.6% of every evidence-pool byte was scaffolding
around 146-character text blocks, and 94% of block sends were repeats. The fix
is not a bigger ceiling; it is not sending the bytes until they are needed.

A spilled result becomes a preview plus a locator plus retrieval guidance. The
full text is written to a private file and can be read back with an offset. If
the write fails, the original content stays visible: degraded recall is
acceptable, silent truncation is not.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

HEAD_CHARS = 600
TAIL_CHARS = 300
PREVIEW_MARKER = "[spilled-result]"
RESULT_HANDLE = re.compile(r"result-[0-9a-f]{32}-[0-9a-f]{64}")


class SpillStore:
    """Store oversized text outside the context and hand back a locator."""

    def __init__(self, directory, *, max_inline_tokens=None, meter=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_inline_tokens = max_inline_tokens
        self.meter = meter
        self.written = []

    def _tokens(self, text):
        if self.meter is not None:
            return self.meter.measure_text(text)
        return len(text) // 2

    def _write(self, text):
        data = text.encode("utf-8")
        handle = "result-" + secrets.token_hex(16) + "-" + hashlib.sha256(data).hexdigest()
        path = self.directory / (handle + ".txt")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return handle

    def apply(self, result):
        """Return ``result`` unchanged, or a preview carrying a locator."""
        if self.max_inline_tokens is None:
            return result
        content = result.content or ""
        if self._tokens(content) <= self.max_inline_tokens:
            return result
        try:
            handle = self._write(content)
        except OSError:
            # Keeping the payload visible is better than losing it.
            return result
        self.written.append(dict(tool=result.name, handle=handle,
                                 characters=len(content)))
        preview = (
            "%s output was %d characters and has been stored outside this "
            "conversation.\nhandle: %s\ntotal_characters: %d\n\n"
            "Read it back with read_spilled(handle, start, end). Read only the "
            "range you need; the full text is not repeated here.\n\n"
            "--- head ---\n%s\n\n--- tail ---\n%s"
            % (result.name, len(content), handle, len(content),
               content[:HEAD_CHARS], content[-TAIL_CHARS:]))
        result.content = preview
        result.metadata = dict(result.metadata or {}, spilled=True,
                               characters=len(content), handle=handle)
        return result


def read_spilled(handle, start=0, end=None, *, allowed_root):
    """Resolve a receipt only inside its owning store; verify bytes on every read."""
    if not isinstance(handle, str) or not RESULT_HANDLE.fullmatch(handle):
        raise ValueError("INVALID_RESULT_HANDLE")
    target = Path(allowed_root) / (handle + ".txt")
    try:
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            data = stream.read()
    except OSError:
        raise ValueError("RESULT_HANDLE_UNAVAILABLE") from None
    if hashlib.sha256(data).hexdigest() != handle.rsplit("-", 1)[1]:
        raise ValueError("RESULT_CONTENT_CHANGED")
    text = data.decode("utf-8")
    if type(start) is not int or not 0 <= start <= len(text):
        raise ValueError("INVALID_RESULT_RANGE")
    if end is None:
        end = len(text)
    if type(end) is not int or end < start:
        raise ValueError("INVALID_RESULT_RANGE")
    end = min(end, len(text))
    return dict(handle=handle, total_characters=len(text), start=start, end=end, text=text[start:end])
