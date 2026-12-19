"""Ad/spam filtering, deduplication hashing and media type classification."""
from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

MEDIA_TYPES = ("channel", "file", "video", "photo", "link", "text")

# ---------------------------------------------------------------- text helpers

_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/|telegram\.me/)\S+", re.IGNORECASE)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_PUNCT_SPACE_RE = re.compile(r"\s+")


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0xFE0F, 0x200D, 0x20E3)
        or 0x1F1E6 <= cp <= 0x1F1FF
    )


def count_emoji(text: str) -> int:
    return sum(1 for ch in text if _is_emoji_char(ch) and ord(ch) not in (0xFE0F, 0x200D))


def strip_emoji(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji_char(ch))


def normalize_text(text: str) -> str:
    """NFKC, lowercase, remove zero-width chars and collapse whitespace (keeps URLs)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = _ZERO_WIDTH_RE.sub("", t)
    t = t.lower()
    return _PUNCT_SPACE_RE.sub(" ", t).strip()


def content_hash(text: str, extra: str = "") -> str:
    """SHA-256 of normalized content with URLs and emoji removed, so that
    identical forwarded spam that only differs by tracking links/emoji collides."""
    t = normalize_text(text)
    t = _URL_RE.sub(" ", t)
    t = strip_emoji(t)
    t = re.sub(r"[\W_]+", "", t, flags=re.UNICODE)
    if not t and extra:
        t = re.sub(r"[\W_]+", "", normalize_text(extra), flags=re.UNICODE)
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def meaningful_length(text: str) -> int:
    """Length of text without emoji, punctuation and whitespace."""
    t = strip_emoji(normalize_text(text))
    return len(re.sub(r"[\W_]+", "", t, flags=re.UNICODE))


# ---------------------------------------------------------------- media types

FILE_EXTENSIONS = (
    ".pdf", ".epub", ".mobi", ".azw3", ".djvu", ".zip", ".rar", ".7z", ".tar", ".gz", ".apk", ".exe",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".mp3", ".flac", ".iso", ".dmg",
)


def classify_media(
    *,
    has_document: bool = False,
    has_video: bool = False,
    has_photo: bool = False,
    has_link_preview: bool = False,
    urls: list[str] | None = None,
    is_channel: bool = False,
) -> str:
    """Return one of: channel, file, video, photo, link, text."""
    if is_channel:
        return "channel"
    if has_document:
        return "file"
    if has_video:
        return "video"
    if has_photo:
        return "photo"
    urls = urls or []
    if has_link_preview or urls:
        lowered = [u.lower().split("?")[0] for u in urls]
        if any(u.endswith(FILE_EXTENSIONS) for u in lowered):
            return "file"
        return "link"
    return "text"


# ---------------------------------------------------------------- ban rules

@dataclass
class BanRule:
    pattern: str
    is_regex: bool = False
    source: str = "default"
    _compiled: re.Pattern[str] | None = field(default=None, repr=False, compare=False)

    def compile(self) -> bool:
        try:
            if self.is_regex:
                self._compiled = re.compile(self.pattern, re.IGNORECASE)
            else:
                self._compiled = re.compile(re.escape(normalize_text(self.pattern)), re.IGNORECASE)
            return True
        except re.error as exc:
            log.warning("Invalid ban regex %r: %s", self.pattern, exc)
            return False

    def matches(self, normalized_text: str) -> bool:
        return self._compiled is not None and self._compiled.search(normalized_text) is not None


def parse_rules_file(path: str | Path) -> list[BanRule]:
    """Rule file format: one rule per line; 're:' prefix marks a regex; '#' starts a comment."""
    rules: list[BanRule] = []
    p = Path(path)
    if not p.exists():
        return rules
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("re:"):
            rules.append(BanRule(line[3:].strip(), True, "default"))
        else:
            rules.append(BanRule(line, False, "default"))
    return rules


@dataclass
class FilterResult:
    blocked: bool
    reason: str = ""


class SpamFilter:
    """Combines default rules, DB rules and heuristics (emoji spam, too short)."""

    def __init__(
        self,
        rules: list[BanRule] | None = None,
        *,
        min_text_length: int = 2,
        max_emoji: int = 12,
        max_emoji_ratio: float = 0.5,
    ):
        self.min_text_length = min_text_length
        self.max_emoji = max_emoji
        self.max_emoji_ratio = max_emoji_ratio
        self.rules: list[BanRule] = []
        self.set_rules(rules or [])

    def set_rules(self, rules: list[BanRule]) -> None:
        compiled: list[BanRule] = []
        seen: set[tuple[str, bool]] = set()
        for r in rules:
            key = (r.pattern.lower(), r.is_regex)
            if key in seen:
                continue
            seen.add(key)
            if r.compile():
                compiled.append(r)
        self.rules = compiled

    @classmethod
    def from_file(cls, path: str | Path, **kwargs) -> SpamFilter:
        return cls(parse_rules_file(path), **kwargs)

    def check(self, text: str, *, has_media: bool = False, extra: str = "") -> FilterResult:
        full = (text or "")
        if extra:
            full = f"{full}\n{extra}".strip()
        norm = normalize_text(full)

        # 1) too short / empty (unless it carries a named file)
        if meaningful_length(full) < self.min_text_length and not (has_media and extra):
            return FilterResult(True, "too_short")

        # 2) keyword / regex blocklist
        for rule in self.rules:
            if rule.matches(norm):
                return FilterResult(True, f"rule:{rule.pattern}")

        # 3) emoji spam
        emoji = count_emoji(full)
        visible = len(re.sub(r"\s+", "", full))
        if emoji >= self.max_emoji and visible and emoji / visible >= self.max_emoji_ratio:
            return FilterResult(True, "emoji_spam")
        if emoji >= 6 and meaningful_length(full) <= 3:
            return FilterResult(True, "emoji_spam")

        return FilterResult(False)

