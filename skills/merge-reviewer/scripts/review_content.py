"""Shared safe decoding and display redaction for captured source content."""
from __future__ import annotations

from collections import OrderedDict
from pathlib import PurePosixPath
import hashlib
import base64
import binascii
import re

_BINARY_SUFFIXES = {
    ".dll", ".exe", ".so", ".dylib", ".pdb", ".class", ".jar", ".war", ".ear",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf", ".zip",
    ".7z", ".gz", ".bz2", ".xz", ".rar", ".woff", ".woff2", ".ttf", ".otf",
    ".mp3", ".mp4", ".mov", ".avi", ".sqlite", ".db", ".bin", ".dat",
}
_MAGIC = (b"\x7fELF", b"\x89PNG\r\n\x1a\n", b"PK\x03\x04", b"\xff\xd8\xff")
_SENSITIVE = re.compile(
    r"(?i)([\"']?\b(?:password|passwd|pwd|token|api[_-]?key|secret|access[_-]?key|"
    r"private[_-]?key|client[_-]?secret|credential|authorization|connection[_-]?string)\b[\"']?"
    r"\s*[=:]\s*)(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^;,\s&)\]}]+)"
)
_SENSITIVE_LINE = re.compile(r"(?i)\b(?:data\s*source|initial\s*catalog|server|host)\s*=")
_LITERAL = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' ''', re.VERBOSE)
_SOURCE_SUFFIXES = {".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".rs", ".kt", ".vb", ".cpp", ".c", ".h"}
_CONFIG_LOOKUP = re.compile(
    r'''(?:[A-Za-z_]\w*\.)*GetConnectionString\(\s*(?:"[A-Za-z0-9_.:-]+"|'[A-Za-z0-9_.:-]+'|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*$'''
)
_URL_CREDENTIALS = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_BEARER = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/-]+=*")
_BASIC = re.compile(r"(?i)(\bBasic\s+)([A-Za-z0-9_+/-]+={0,2})")
_CREDENTIAL_CONTEXT = re.compile(r"(?i)password|passwd|pwd|secret|credential|authorization|authenticationheadervalue|"
                                 r"api[_-]?key|access[_-]?key|private[_-]?key|\b\w*token\s*\(")
_HTTP_CONTEXT = re.compile(r"(?i)authenticationheadervalue|\bauthorization\b|\bheaders?\s*\.")
_PRIVATE_KEY = re.compile(r"(?i)-----BEGIN [^-]*PRIVATE KEY-----")
_PRIVATE_END = re.compile(r"(?i)-----END [^-]*PRIVATE KEY-----")


def redact_auth_lines(lines):
    """Keep header schemes and call structure while hiding credential literals."""
    output, depth, http, literal_index = [], 0, False, 0

    def basic(match):
        token = match.group(2)
        if re.search(r"(?i)\bauthorization\b", line):
            return match.group(1) + "[已遮蔽]"
        try:
            decoded = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        except (ValueError, binascii.Error):
            return match.group(0)
        # Ordinary prose such as 'Basic arithmetic' is not an encoded credential.
        return match.group(1) + "[已遮蔽]" if b":" in decoded else match.group(0)

    for line in lines:
        value = _BASIC.sub(basic, _BEARER.sub(r"\1[已遮蔽]", line))
        structural = _LITERAL.sub("", value)
        context = bool(_CREDENTIAL_CONTEXT.search(structural))
        if not depth:
            literal_index = 0
            http = bool(_HTTP_CONTEXT.search(structural))
        if depth or context:
            def literal(match):
                nonlocal literal_index
                raw = match.group(0)
                body, quote = raw[1:-1], raw[0]
                first = literal_index == 0
                literal_index += 1
                if http and first and body.lower() in ("basic", "bearer", "authorization"):
                    return raw
                prefix = re.match(r"(?i)^(Basic|Bearer)\s+", body) if http else None
                masked = prefix.group(0) + "[已遮蔽]" if prefix else "[已遮蔽]"
                return quote + masked + quote
            value = _LITERAL.sub(literal, value)
            if not line.lstrip().startswith(("#", "//", "/*", "*")):
                depth = max(0, depth + structural.count("(") - structural.count(")"))
        output.append(value)
    return output, output != list(lines)


def binary_path(path):
    return PurePosixPath(path.replace("\\", "/")).suffix.lower() in _BINARY_SUFFIXES


class DisplayCache:
    """One operation only. Never substitute a cached display for checking the source."""

    def __init__(self, limit=32 * 1024 * 1024):
        self.limit = limit
        self.size = 0
        self.items = OrderedDict()

    def display(self, data, path, digest=None):
        key = (digest or hashlib.sha256(data).hexdigest(), path)
        if key in self.items:
            self.items.move_to_end(key)
            return self.items[key][0]
        lines, encoding, lossy = decode_source(data, path)
        shown, redacted = (None, False) if lines is None else redact_lines(lines, path)
        result = shown, encoding, lossy, redacted
        # Include per-line/list overhead, especially for files with many blank lines.
        size = 512 + len(path) * 4 + sum(112 + 4 * len(s) for s in shown or ())
        if size <= self.limit:
            while self.size + size > self.limit:
                self.size -= self.items.popitem(last=False)[1][1]
            self.items[key] = result, size
            self.size += size
        return result


def binary_controls(raw: bytes) -> bool:
    """Share the byte-level binary check with fast negative ASCII searches."""
    sample = raw[:8192]
    return sum(byte < 9 or 13 < byte < 32 for byte in sample) > .05 * len(sample)


def ascii_text(raw: bytes, *, pre_v5=False) -> bool:
    return (raw.isascii() and b"\0" not in raw and not raw.startswith(_MAGIC)
            and not (pre_v5 and raw.startswith(b"MZ")) and not binary_controls(raw))


def decode_source(raw: bytes, path: str = "", *, keepends=False, pre_v5=False) -> tuple[list[str] | None, str | None, bool]:
    """Return byte-line-aligned text, encoding label, and whether decoding lost data.

    UTF-8 and BOM-marked UTF-16 are preferred. Taiwan legacy text is tried as
    CP950. Unknown byte sequences get a visibly lossy UTF-8 replacement view;
    binary blobs are returned without fabricated text lines.
    """
    if binary_path(path) or any(raw.startswith(magic) for magic in _MAGIC):
        return None, None, False
    # "MZ" alone also begins ordinary identifiers. Executables are excluded
    # by suffix, a NUL in their header or the binary control-byte check.
    if pre_v5 and raw.startswith(b"MZ"):
        return None, None, False
    if not pre_v5 and raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return None, None, False
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif b"\0" in raw:
        return None, None, False
    else:
        encoding = None
        for candidate in ("utf-8", "cp950"):
            try:
                raw.decode(candidate, errors="strict")
            except UnicodeDecodeError:
                continue
            encoding = candidate
            break
    if encoding is None:
        return [line.decode("utf-8", errors="replace") for line in raw.splitlines()], "unknown", True
    try:
        decoded = raw.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        return [line.decode("utf-8", errors="replace") for line in raw.splitlines()], "unknown", True
    # Frozen reads count CR, LF and CRLF, but not Unicode separators.
    if encoding == "utf-16":
        sample = decoded[:4096]
        if not pre_v5 and ("\0" in decoded or sum(ord(c) < 9 or 13 < ord(c) < 32 for c in sample) > .05 * len(sample)):
            return None, None, False
        # Split only on physical CR/LF delimiters. str.splitlines() also treats
        # Unicode separators as lines, which would break Git byte line numbers.
        lines, start = [], 0
        for match in re.finditer(r"\r\n?|\n", decoded):
            lines.append(decoded[start:match.end() if keepends else match.start()])
            start = match.end()
        if start < len(decoded) or not lines:
            lines.append(decoded[start:])
        lines[0] = lines[0].removeprefix("\ufeff")
    else:
        lines = [line.decode(encoding, errors="strict") for line in raw.splitlines(keepends=keepends)]
        if encoding == "utf-8" and lines:
            lines[0] = lines[0].removeprefix("\ufeff")
    if encoding != "utf-16" and binary_controls(raw):
        return None, None, False
    return lines, encoding, False


def encoding_only(old_oid, new_oid, lines):
    """Different non-missing byte strings with identical lossless physical lines."""
    return (old_oid != new_oid and all(oid and oid.strip("0") for oid in (old_oid, new_oid))
            and lines[0] is not None and lines[0] == lines[1])


def git_aligned(raw, encoding, lines):
    """Git uses LF only. Frozen reads also recognize bare CR and UTF-16."""
    return encoding != "utf-16" and len(lines) == raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))


def git_line_numbers(raw, encoding, lines):
    """Map each decoded read position to its containing LF-delimited row."""
    if git_aligned(raw, encoding, lines):
        return range(1, len(lines) + 1)
    if encoding == "utf-16":
        # NUL-bearing UTF-16 is not usable as native grep or patch evidence.
        return ()
    numbers, number = [], 1
    for row in raw.splitlines(keepends=True):
        numbers.append(number)
        number += row.endswith(b"\n")
    return numbers


def has_trailing_newline(raw: bytes, encoding: str) -> bool:
    """Tell display callers whether the decoded source ended with a line break."""
    if encoding == "utf-16":
        return raw.decode(encoding).endswith(("\n", "\r"))
    return raw.endswith((b"\n", b"\r"))


def line_count(raw, path):
    """Use the same physical lines as read, including BOM-marked UTF-16."""
    lines, _, _ = decode_source(raw, path)
    return len(lines) if lines is not None else len(raw.splitlines())


def redact_lines(lines: list[str], path: str = "") -> tuple[list[str], bool]:
    """Mask common secret values while preserving one output row per source row."""
    suffix = PurePosixPath(path.replace("\\", "/")).suffix.lower()
    if suffix in {".pem", ".key", ".pfx", ".p12"}:
        return (["[私鑰內容已省略]" for _ in lines], bool(lines))
    auth_visible, changed = redact_auth_lines(lines)
    result, in_private_key = [], False
    for line in auth_visible:
        if in_private_key or _PRIVATE_KEY.search(line):
            in_private_key = True
            result.append("[私鑰內容已省略]")
            changed = True
            if _PRIVATE_END.search(line):
                in_private_key = False
            continue
        literals = list(_LITERAL.finditer(line))

        def in_literal(position):
            return any(item.start() <= position < item.end() for item in literals)

        connection = _SENSITIVE_LINE.search(line)
        if connection and (suffix not in _SOURCE_SUFFIXES or in_literal(connection.start())):
            result.append("[含認證或連線設定的行已省略]")
            changed = True
            continue
        # Mask the token before assignment matching can consume the word Bearer.
        value = _BEARER.sub(r"\1[已遮蔽]", line)
        literals = list(_LITERAL.finditer(value))

        def assignment(match):
            supplied = match.group(2)
            # This argument names configuration; it is not the returned value.
            # Closing ')' lies outside the assignment match's bare-value token.
            if suffix in _SOURCE_SUFFIXES and not in_literal(match.start()) and _CONFIG_LOOKUP.fullmatch(supplied):
                return match.group(0)
            if (suffix in _SOURCE_SUFFIXES and not in_literal(match.start())
                    and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]*", supplied)):
                return match.group(0)
            if supplied == "{":  # A configuration section has no credential value.
                return match.group(0)
            return match.group(1) + "[已遮蔽]"

        value = _SENSITIVE.sub(assignment, value)
        value = _URL_CREDENTIALS.sub(r"\1[已遮蔽]@", value)
        result.append(value)
        changed |= value != line
    return result, changed
