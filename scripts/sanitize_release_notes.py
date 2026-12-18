#!/usr/bin/env python3
"""Release notes curation config, public sanitization, and fail-fast leak gate.

Zero third-party dependencies. Used by resolve_release.py (fail-fast precheck)
and publish_release.py (dual-track isolation and hard leak gate before publishing
to public_release_repo).
"""
import base64
import json
import re
import zlib

DEFAULT_NOTES_CURATED_DIR = "docs/release-notes"
DEFAULT_NOTES_FILENAME_TEMPLATE = "v{version}.md"
DEFAULT_NOTES_PUBLIC_MODE = "curated_or_sanitized"
VALID_PUBLIC_NOTES_MODES = ("curated_or_sanitized", "curated_only", "sanitized_auto")
DEFAULT_FALLBACK_PUBLIC_NOTES = "本版本包含常规稳定性优化与细节改进。"

INTERNAL_COMMIT_TYPES = frozenset({"ci", "chore", "build", "test", "qa"})
CATEGORY_ORDER = ("feat", "fix", "perf", "other")
CATEGORY_HEADERS = {
    "feat": "### ✨ 新功能",
    "fix": "### 🐛 问题修复",
    "perf": "### ⚡ 性能优化",
    "other": "### 🔧 体验与改进",
}

CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]*)\))?(?P<breaking>!)?\s*[:：]\s*(?P<desc>.+)$"
)
LIST_ITEM_RE = re.compile(r"^\s*[-*+]\s+(?P<body>.+?)\s*$")
FULL_CHANGELOG_LINE_RE = re.compile(
    r"^\s*(?:\*{0,2}Full\s+Changelog\*{0,2}\s*:|Full\s+Changelog\s*:).*$",
    re.IGNORECASE,
)
NEW_CONTRIBUTORS_HEADING_RE = re.compile(r"^\s*#{1,6}\s+New\s+Contributors\s*$", re.IGNORECASE)
WHATS_CHANGED_HEADING_RE = re.compile(r"^\s*#{1,6}\s+What['’]s\s+Changed\s*$", re.IGNORECASE)
FIRST_CONTRIB_LINE_RE = re.compile(
    r"^\s*[-*+]\s+@?[A-Za-z0-9-]+\s+made\s+their\s+first\s+contribution\b.*$",
    re.IGNORECASE,
)

# Sanitization patterns
BY_AUTHOR_RE = re.compile(
    r"\s+by\s+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\b",
    re.IGNORECASE,
)
STANDALONE_HANDLE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?![A-Za-z0-9_.-]*\.[A-Za-z]{2,})"
)
IN_GITHUB_URL_RE = re.compile(
    r"\s+in\s+https?://github\.com/[^\s)]+/(?:pull|issues|commit|compare)/[^\s)]+",
    re.IGNORECASE,
)
GITHUB_INTERNAL_URL_RE = re.compile(
    r"https?://github\.com/[^\s)]+/(?:pull|issues|commit|compare)/[^\s)]+",
    re.IGNORECASE,
)
PAREN_ISSUE_REF_RE = re.compile(r"\s*[\(（]\s*#\d+(?:\s*[,，]\s*#\d+)*\s*[\)）]")
BARE_ISSUE_REF_RE = re.compile(r"(?<![A-Za-z0-9_/])#\d+\b")

# Hard leak gate patterns
INTERNAL_ROUTE_RE = re.compile(r"(?:/pull/\d+|/compare/[^\s)]+)", re.IGNORECASE)
LOCAL_PATH_PATTERNS = (
    ("local-unix-home", re.compile(r"(?<![A-Za-z0-9])/(?:home|Users)/[^\s`\"')]+")),
    ("local-win-user", re.compile(r"[A-Za-z]:\\Users\\[^\s`\"')]+")),
    ("file-uri", re.compile(r"file://[^\s`\"')]+", re.IGNORECASE)),
)
PRIVATE_NETWORK_PATTERNS = (
    ("private-ip-10", re.compile(r"(?<![\d.])10\.\d{1,3}\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("private-ip-192", re.compile(r"(?<![\d.])192\.168\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("private-ip-172", re.compile(r"(?<![\d.])172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("tailscale-cgnat", re.compile(r"(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("tailscale-domain", re.compile(r"\b[A-Za-z0-9-]+\.ts\.net\b", re.IGNORECASE)),
    ("localhost-port", re.compile(r"\blocalhost:\d+\b", re.IGNORECASE)),
)
SECRET_PATTERNS = (
    ("github-token", re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("api-key-sk", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("bearer-token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.IGNORECASE)),
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)


class PublicNotesLeakError(ValueError):
    """Raised when public release notes fail the hard sanitization gate."""

    def __init__(self, violations: list[str]):
        self.violations = list(violations)
        summary = "\n".join(f"  - {v}" for v in self.violations)
        super().__init__(
            f"Public release notes failed hard sanitization gate ({len(self.violations)} violation(s)):\n{summary}"
        )


def is_safe_relative_path(raw: str) -> bool:
    """Return True if raw is a non-empty relative path without '..' or drive prefixes."""
    trimmed = (raw or "").strip()
    if not trimmed or trimmed.startswith("/") or trimmed.startswith("\\"):
        return False
    if len(trimmed) >= 2 and trimmed[0].isalpha() and trimmed[1] == ":":
        return False
    parts = re.split(r"[/\\]", trimmed)
    return all(part != ".." for part in parts)


def encode_release_notes(notes: str) -> str:
    """Base64-encode release notes for safe GHA job output transport."""
    if not notes:
        return ""
    return base64.b64encode(notes.encode("utf-8")).decode("ascii")


def decode_release_notes(raw_plain: str = "", raw_b64: str = "") -> str:
    """Decode release notes from Base64 (preferred) or plaintext fallback."""
    encoded = (raw_b64 or "").strip()
    if encoded:
        return base64.b64decode(encoded.encode("ascii")).decode("utf-8")
    return raw_plain or ""


def encode_notes_config(cfg: dict) -> str:
    """Zlib+Base64-encode normalized notes_config JSON for safe GHA job output transport.

    GitHub Actions drops any job output whose plaintext or Base64-decoded value
    contains a registered secret as a substring (for example TARGET_REPO inside
    forbidden_patterns). Compressing with zlib before Base64 (prefixed with
    `z1:`) prevents false-positive secret masking across job boundaries.
    """
    payload = json.dumps(resolve_notes_config(cfg), separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(payload, level=9)
    return "z1:" + base64.b64encode(compressed).decode("ascii")


def decode_notes_config(raw_plain: str = "", raw_b64: str = "") -> dict:
    """Decode notes_config from `z1:` zlib+Base64 (preferred), legacy Base64, or JSON plaintext."""
    encoded = (raw_b64 or "").strip()
    if encoded:
        if encoded.startswith("z1:"):
            decoded = zlib.decompress(base64.b64decode(encoded[3:].encode("ascii"))).decode("utf-8").strip()
        else:
            decoded = base64.b64decode(encoded.encode("ascii")).decode("utf-8").strip()
        return resolve_notes_config(json.loads(decoded) if decoded else {})
    plain = (raw_plain or "").strip()
    return resolve_notes_config(json.loads(plain) if plain else {})


def resolve_notes_config(raw_notes: object) -> dict:
    """Validate and normalize optional `[release.notes]` configuration."""
    if raw_notes is None:
        raw: dict = {}
    elif isinstance(raw_notes, dict):
        raw = raw_notes
    else:
        raise ValueError("[release.notes] must be a TOML table")

    curated_dir = str(raw.get("curated_dir", DEFAULT_NOTES_CURATED_DIR)).strip()
    if not is_safe_relative_path(curated_dir):
        raise ValueError(
            f"Invalid [release.notes].curated_dir '{curated_dir}': must be a safe relative path without '..'"
        )

    filename_template = str(raw.get("filename_template", DEFAULT_NOTES_FILENAME_TEMPLATE)).strip()
    if not is_safe_relative_path(filename_template):
        raise ValueError(
            f"Invalid [release.notes].filename_template '{filename_template}': must be a safe relative path without '..'"
        )

    public_mode = str(raw.get("public_mode", DEFAULT_NOTES_PUBLIC_MODE)).strip().lower()
    if public_mode not in VALID_PUBLIC_NOTES_MODES:
        raise ValueError(
            f"Invalid [release.notes].public_mode '{public_mode}': "
            f"expected one of {', '.join(VALID_PUBLIC_NOTES_MODES)}"
        )

    require_curated = raw.get("require_curated")
    if require_curated is not None and not isinstance(require_curated, bool):
        raise ValueError("[release.notes].require_curated must be a boolean")
    if require_curated is True:
        public_mode = "curated_only"

    def _bool_field(key: str, default: bool = True) -> bool:
        val = raw.get(key, default)
        if not isinstance(val, bool):
            raise ValueError(f"[release.notes].{key} must be a boolean")
        return val

    sanitize_public = _bool_field("sanitize_public", True)
    strip_authors = _bool_field("strip_authors", True)
    strip_private_urls = _bool_field("strip_private_urls", True)
    strip_full_changelog = _bool_field("strip_full_changelog", True)
    strip_issue_refs = _bool_field("strip_issue_refs", True)
    fail_on_leak = _bool_field("fail_on_leak", True)

    raw_patterns = raw.get("forbidden_patterns")
    forbidden_patterns: list[str] = []
    if raw_patterns is not None:
        if not isinstance(raw_patterns, list):
            raise ValueError("[release.notes].forbidden_patterns must be a list of regex strings")
        for idx, item in enumerate(raw_patterns):
            pat = str(item)
            if not pat.strip():
                raise ValueError(f"[release.notes].forbidden_patterns[{idx}] must not be empty")
            try:
                re.compile(pat)
            except re.error as exc:
                raise ValueError(
                    f"Invalid regex in [release.notes].forbidden_patterns[{idx}] '{pat}': {exc}"
                ) from exc
            forbidden_patterns.append(pat)

    return {
        "curated_dir": curated_dir.replace("\\", "/").strip("/"),
        "filename_template": filename_template.replace("\\", "/").strip("/"),
        "public_mode": public_mode,
        "require_curated": public_mode == "curated_only",
        "sanitize_public": sanitize_public,
        "strip_authors": strip_authors,
        "strip_private_urls": strip_private_urls,
        "strip_full_changelog": strip_full_changelog,
        "strip_issue_refs": strip_issue_refs,
        "forbidden_patterns": forbidden_patterns,
        "fail_on_leak": fail_on_leak,
    }


def render_curated_path(notes_cfg: dict, *, version: str, tag: str) -> str:
    """Expand curated_dir + filename_template into a normalized safe POSIX repo path."""
    curated_dir = str(notes_cfg.get("curated_dir") or DEFAULT_NOTES_CURATED_DIR).strip().replace("\\", "/").strip("/")
    template = str(notes_cfg.get("filename_template") or DEFAULT_NOTES_FILENAME_TEMPLATE).strip().replace("\\", "/").strip("/")
    filename = template.replace("{version}", version).replace("{tag}", tag)
    full = f"{curated_dir}/{filename}" if curated_dir else filename
    if not is_safe_relative_path(full):
        raise ValueError(f"Resolved curated release notes path '{full}' is not a safe relative path")
    return full


def _strip_markdown_link_urls(text: str, private_repo: str) -> str:
    """Replace Markdown links pointing to private/internal GitHub routes with plain text."""
    def _repl(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2)
        if GITHUB_INTERNAL_URL_RE.search(url):
            return label
        if private_repo and re.search(re.escape(private_repo) + r"(?![A-Za-z0-9_.-])", url, re.IGNORECASE):
            return label
        return match.group(0)

    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", _repl, text)


def _strip_sensitive_inline(text: str, *, private_repo: str, cfg: dict) -> str:
    """Strip authors, private URLs, private repo slugs, and internal issue refs from a line."""
    s = text.strip()
    if cfg.get("strip_private_urls", True):
        s = _strip_markdown_link_urls(s, private_repo)
        s = IN_GITHUB_URL_RE.sub("", s)
        s = GITHUB_INTERNAL_URL_RE.sub("", s)
        if private_repo:
            priv_url_re = re.compile(
                r"https?://github\.com/" + re.escape(private_repo) + r"(?![A-Za-z0-9_.-])[^\s)]*",
                re.IGNORECASE,
            )
            priv_slug_re = re.compile(
                re.escape(private_repo) + r"(?![A-Za-z0-9_.-])",
                re.IGNORECASE,
            )
            s = priv_url_re.sub("", s)
            s = priv_slug_re.sub("", s)

    if cfg.get("strip_authors", True):
        s = BY_AUTHOR_RE.sub("", s)
        s = STANDALONE_HANDLE_RE.sub("", s)

    if cfg.get("strip_issue_refs", True):
        s = PAREN_ISSUE_REF_RE.sub("", s)
        s = BARE_ISSUE_REF_RE.sub("", s)

    # Clean up dangling punctuation and extra spaces
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = re.sub(r"\s+([,.;:，。；：])", r"\1", s)
    s = re.sub(r"\s+by\s*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s+in\s*$", "", s, flags=re.IGNORECASE).strip()
    return s


def _classify_and_clean_entry(raw_entry: str, *, private_repo: str, cfg: dict) -> tuple[str | None, str]:
    """Classify a single change entry into ('feat'|'fix'|'perf'|'other'|None, cleaned_desc)."""
    cleaned = _strip_sensitive_inline(raw_entry, private_repo=private_repo, cfg=cfg)
    if not cleaned:
        return None, ""

    m = CONVENTIONAL_PREFIX_RE.match(cleaned)
    if m:
        ctype = m.group("type").lower()
        desc = m.group("desc").strip()
        if ctype in INTERNAL_COMMIT_TYPES:
            return None, ""
        # Re-strip trailing refs/whitespace after prefix removal
        desc = _strip_sensitive_inline(desc, private_repo=private_repo, cfg=cfg)
        if not desc:
            return None, ""
        if ctype == "feat":
            return "feat", desc
        if ctype == "fix":
            return "fix", desc
        if ctype == "perf":
            return "perf", desc
        return "other", desc

    # Filter obvious merge/revert noise if empty after cleaning
    if re.match(r"^Merge\s+(?:pull\s+request|branch)\b", cleaned, re.IGNORECASE):
        return None, ""

    return "other", cleaned


def sanitize_public_notes(
    raw_markdown: str,
    *,
    private_repo: str = "",
    cfg: dict | None = None,
) -> str:
    """Sanitize raw release notes and group user-facing entries into Chinese sections.

    Never returns an empty string; falls back to DEFAULT_FALLBACK_PUBLIC_NOTES when
    all entries are filtered out or input is empty.
    """
    eff_cfg = resolve_notes_config(cfg) if cfg is not None else resolve_notes_config({})
    text = (raw_markdown or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return DEFAULT_FALLBACK_PUBLIC_NOTES

    buckets: dict[str, list[str]] = {k: [] for k in CATEGORY_ORDER}
    seen_entries: set[str] = set()
    skip_section = False

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if eff_cfg.get("strip_full_changelog", True) and FULL_CHANGELOG_LINE_RE.match(stripped):
            continue
        if NEW_CONTRIBUTORS_HEADING_RE.match(stripped):
            skip_section = True
            continue
        if re.match(r"^#{1,6}\s+", stripped):
            skip_section = False
            if WHATS_CHANGED_HEADING_RE.match(stripped):
                continue
            # Other headings inside raw auto-notes are ignored during recategorization
            continue
        if skip_section or FIRST_CONTRIB_LINE_RE.match(stripped):
            continue

        item_match = LIST_ITEM_RE.match(line)
        candidate = item_match.group("body") if item_match else stripped
        cat, desc = _classify_and_clean_entry(candidate, private_repo=private_repo, cfg=eff_cfg)
        if not cat or not desc:
            continue
        norm_key = desc.lower()
        if norm_key in seen_entries:
            continue
        seen_entries.add(norm_key)
        buckets[cat].append(desc)

    sections: list[str] = []
    for cat in CATEGORY_ORDER:
        items = buckets[cat]
        if not items:
            continue
        block = [CATEGORY_HEADERS[cat], ""]
        block.extend(f"- {item}" for item in items)
        sections.append("\n".join(block))

    if not sections:
        return DEFAULT_FALLBACK_PUBLIC_NOTES
    return "\n\n".join(sections)


def _redact_snippet(line: str, max_len: int = 80) -> str:
    """Produce a safe log snippet with any secret-like tokens redacted."""
    s = line.strip()
    for _, pat in SECRET_PATTERNS:
        s = pat.sub("[REDACTED_SECRET]", s)
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def assert_public_notes_clean(
    text: str,
    *,
    private_repo: str = "",
    cfg: dict | None = None,
    raise_on_violation: bool = True,
) -> list[str]:
    """Audit final public release notes and block on any sensitive leak pattern.

    Returns list of human-readable violation descriptions (with secrets redacted).
    Raises PublicNotesLeakError when violations are found and fail_on_leak is True
    (and raise_on_violation is True).
    """
    eff_cfg = resolve_notes_config(cfg) if cfg is not None else resolve_notes_config({})
    violations: list[str] = []
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")

    priv = (private_repo or "").strip()
    priv_slug_re = (
        re.compile(re.escape(priv) + r"(?![A-Za-z0-9_.-])", re.IGNORECASE) if priv else None
    )
    custom_patterns = [
        (pat, re.compile(pat))
        for pat in eff_cfg.get("forbidden_patterns", [])
    ]

    in_fenced_code = False
    for line_no, line in enumerate(normalized.split("\n"), start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fenced_code = not in_fenced_code
            continue

        # 1. Secret / token traces (checked even inside code blocks!)
        for label, pat in SECRET_PATTERNS:
            if pat.search(line):
                violations.append(
                    f"line {line_no}: secret/token trace ({label}) detected -> [REDACTED_SECRET]"
                )

        # 2. Private repository name / URL
        if priv_slug_re and priv_slug_re.search(line):
            violations.append(
                f"line {line_no}: private repository reference '{priv}' -> {_redact_snippet(line)}"
            )

        # 3. Internal GitHub routes & Full Changelog
        if FULL_CHANGELOG_LINE_RE.match(stripped):
            violations.append(
                f"line {line_no}: Full Changelog line forbidden in public notes -> {_redact_snippet(line)}"
            )
        if INTERNAL_ROUTE_RE.search(line):
            violations.append(
                f"line {line_no}: internal GitHub route (/pull/ or /compare/) -> {_redact_snippet(line)}"
            )

        # 4. Local paths & private network addresses
        for label, pat in LOCAL_PATH_PATTERNS + PRIVATE_NETWORK_PATTERNS:
            if pat.search(line):
                violations.append(
                    f"line {line_no}: internal path/network trace ({label}) -> {_redact_snippet(line)}"
                )

        # 5. GitHub @handle mentions (outside fenced code blocks)
        if not in_fenced_code:
            m_handle = STANDALONE_HANDLE_RE.search(line)
            if m_handle:
                violations.append(
                    f"line {line_no}: author/account handle '{m_handle.group(0)}' -> {_redact_snippet(line)}"
                )

        # 6. Project-specific custom forbidden patterns
        for raw_pat, compiled in custom_patterns:
            if compiled.search(line):
                violations.append(
                    f"line {line_no}: matched forbidden_pattern /{raw_pat}/ -> {_redact_snippet(line)}"
                )

    if violations and raise_on_violation and eff_cfg.get("fail_on_leak", True):
        raise PublicNotesLeakError(violations)
    return violations
