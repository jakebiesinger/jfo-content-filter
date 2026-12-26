"""Rich-text-aware profanity filter and human-scream closed-caption filter for UE4 subtitles.

Protects Unreal Engine 4 rich-text tags (`<Bold>`, `</>`) and format placeholders
(`{0}`, `{Speaker}`) while filtering profanity and optional human scream captions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from jfo_filter.config import (
    FilterConfig,
    load_profanity_dictionary,
    load_scream_rules,
)

# Splits text into protected UE4 markup/placeholders vs plain prose segments.
_UE4_PROTECTED_TOKEN_RE = re.compile(
    r"(<[^>]+>|\{[A-Za-z0-9_]+\}|\\r\\n|\\n|\\t)"
)

_GRAWLIX_CHARS = "$#@!&%"


@dataclass
class TextChange:
    category: str  # "profanity" or "human_scream_caption"
    original: str
    replacement: str


@dataclass
class TextFilterResult:
    original: str
    filtered: str
    changes: list[TextChange] = field(default_factory=list)

    @property
    def modified(self) -> bool:
        return self.original != self.filtered


def _match_casing(source: str, replacement: str) -> str:
    """Apply the capitalization pattern of `source` onto `replacement`."""
    if not source or not replacement:
        return replacement
    letters = [c for c in source if c.isalpha()]
    if not letters:
        return replacement
    if all(c.isupper() for c in letters) and len(letters) > 1:
        return replacement.upper()
    if source[0].isupper() and not all(c.isupper() for c in letters):
        return replacement[0].upper() + replacement[1:]
    return replacement


def _make_grawlix(word: str) -> str:
    out: list[str] = []
    idx = 0
    for ch in word:
        if ch.isalnum():
            out.append(_GRAWLIX_CHARS[idx % len(_GRAWLIX_CHARS)])
            idx += 1
        else:
            out.append(ch)
    return "".join(out)


def _make_asterisks(word: str, preserve_first_letter: bool) -> str:
    if not word:
        return word
    if preserve_first_letter and len(word) >= 2:
        chars = list(word)
        first_seen = False
        for i, ch in enumerate(chars):
            if ch.isalnum():
                if not first_seen:
                    first_seen = True
                else:
                    chars[i] = "*"
        return "".join(chars)
    return "".join("*" if ch.isalnum() else ch for ch in word)


class SubtitleTextFilter:
    """Filters profanity and optional human-scream closed captions in UE4 strings."""

    def __init__(
        self,
        config: FilterConfig,
        profanity_dict: dict[str, Any] | None = None,
        scream_rules: dict[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.profanity_dict = profanity_dict or load_profanity_dictionary(config.configs_dir)
        self.scream_rules = scream_rules or load_scream_rules(config.configs_dir)

        self._allowlist: set[str] = {
            w.lower() for w in self.profanity_dict.get("allowlist", [])
        }
        self._allowlist.update(w.lower() for w in config.profanity.extra_allowlist)

        self._star_wars_map: dict[str, str] = {
            k.lower(): v
            for k, v in self.profanity_dict.get("star_wars_replacements", {}).items()
        }

        self._profanity_regex = self._compile_profanity_regex()
        self._scream_cue_regexes = [
            re.compile(pat, re.IGNORECASE)
            for pat in self.scream_rules.get("subtitle_scream_cue_patterns", [])
        ]
        self._non_human_cue_exclusions = [
            term.lower()
            for term in self.scream_rules.get("subtitle_non_human_cue_exclusions", [])
        ]

    def _active_profanity_terms(self) -> list[str]:
        presets = self.profanity_dict.get("presets", {})
        terms: list[str] = []
        if self.config.profanity.preset == "mild":
            terms.extend(presets.get("mild", []))
        elif self.config.profanity.preset == "strict":
            terms.extend(presets.get("mild", []))
            terms.extend(presets.get("strict", []))
        # "custom" uses extra_words only
        terms.extend(self.config.profanity.extra_words)

        deduped = {t.strip().lower() for t in terms if t and t.strip()}
        deduped -= self._allowlist
        # Longest phrases first so multi-word idioms match before single words
        return sorted(deduped, key=len, reverse=True)

    def _compile_profanity_regex(self) -> re.Pattern[str] | None:
        if not self.config.profanity.enabled:
            return None
        terms = self._active_profanity_terms()
        if not terms:
            return None
        escaped = [re.escape(t) for t in terms]
        pattern = r"(?<!\w)(?:" + "|".join(escaped) + r")(?!\w)"
        return re.compile(pattern, re.IGNORECASE)

    def _replace_profanity_match(self, matched_text: str) -> str:
        style = self.config.profanity.text_style
        lower = matched_text.lower()
        if style == "asterisks":
            return _make_asterisks(matched_text, self.config.profanity.preserve_first_letter)
        if style == "grawlix":
            return _make_grawlix(matched_text)
        if style == "star_wars":
            lore = self._star_wars_map.get(lower, "kriff")
            return _match_casing(matched_text, lore)
        if style == "redact":
            return "[filtered]"
        if style == "remove":
            return ""
        return _make_asterisks(matched_text, True)

    def _filter_prose_profanity(self, segment: str, changes: list[TextChange]) -> str:
        if self._profanity_regex is None or not segment:
            return segment

        matched_any = False

        def _sub(match: re.Match[str]) -> str:
            nonlocal matched_any
            token = match.group(0)
            if token.lower() in self._allowlist:
                return token
            repl = self._replace_profanity_match(token)
            changes.append(TextChange(category="profanity", original=token, replacement=repl))
            matched_any = True
            return repl

        result = self._profanity_regex.sub(_sub, segment)
        if matched_any and self.config.profanity.text_style == "remove":
            result = _cleanup_removed_spacing(result, strip_edges=False)
        return result

    def _filter_prose_scream_captions(self, segment: str, changes: list[TextChange]) -> str:
        if not (self.config.human_screams.enabled and self.config.human_screams.filter_subtitles):
            return segment
        if not segment or not self._scream_cue_regexes:
            return segment

        replacement = self.config.human_screams.subtitle_replacement
        matched_any = False

        def _sub(match: re.Match[str]) -> str:
            nonlocal matched_any
            cue = match.group(0)
            cue_lower = cue.lower()
            if any(excl in cue_lower for excl in self._non_human_cue_exclusions):
                return cue
            changes.append(
                TextChange(
                    category="human_scream_caption",
                    original=cue,
                    replacement=replacement,
                )
            )
            matched_any = True
            return replacement

        out = segment
        for rx in self._scream_cue_regexes:
            out = rx.sub(_sub, out)
        if matched_any and replacement == "":
            out = _cleanup_removed_spacing(out, strip_edges=False)
        return out

    def filter_text(self, text: str) -> TextFilterResult:
        """Filter a single UE4 localized string while preserving tags and placeholders."""
        if not text:
            return TextFilterResult(original=text, filtered=text)

        changes: list[TextChange] = []
        parts = _UE4_PROTECTED_TOKEN_RE.split(text)
        out_parts: list[str] = []

        for idx, part in enumerate(parts):
            if not part:
                continue
            # Odd indices are protected regex capture groups (tags / placeholders)
            if idx % 2 == 1:
                out_parts.append(part)
            else:
                updated = self._filter_prose_scream_captions(part, changes)
                updated = self._filter_prose_profanity(updated, changes)
                out_parts.append(updated)

        filtered = "".join(out_parts)
        if any(c.replacement == "" for c in changes):
            filtered = _cleanup_removed_spacing(filtered, strip_edges=True)
        return TextFilterResult(original=text, filtered=filtered, changes=changes)


def _cleanup_removed_spacing(text: str, *, strip_edges: bool = True) -> str:
    """Clean up double spaces and space-before-punctuation after word/cue removal."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([,.;:!?])", r"\1", text)
    return text.strip() if strip_edges else text
