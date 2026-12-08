"""HTTP ``entity-tag`` parsing and serialization for pyhaul.

Immutable :class:`EntityTag` values model absent validators, strong / weak tags,
and the ``*`` wildcard used with ``If-Match`` / ``If-None-Match``.

Absent validators use ``opaque_tag is None`` — distinct from a present strong tag
whose opaque is the empty string (wire form ``""``).

Equality and hashing intentionally ignore :attr:`~EntityTag.raw_value` — only
the semantic triple ``(opaque_tag, is_weak, is_wildcard)`` matters — so the same
logical validator compares equal regardless of quoting quirks in the original
header bytes.

An opaque is compared and sent back character by character. A backslash is an ordinary
character: RFC 9110 ``opaque-tag`` is not a ``quoted-string`` and has no escapes.

Checkpoint TLV payloads use :meth:`EntityTag.to_canonical` / :meth:`EntityTag.from_canonical`:
``"<opaque>"``, ``W/"<opaque>"`` or ``*``, or ``<opaque>`` / ``W/<opaque>`` if the server
sent the tag without quotes.

Opaques allow non-ASCII characters, because ``etagc`` includes bytes 0x80-0xFF and HTTP
clients decode those differently. ``"``, ASCII controls and DEL are rejected. Unquoted
opaques also can't contain SP or ``,``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, final

# ─── Module-private grammar helpers ───

# RFC 9110 sets no limit. Longer tags could exceed a server's request header
# limit when sent back, or the checkpoint's 65,535-byte field.
_MAX_TAG_BYTES = 1024

# CR or LF in a tag that is sent back would inject request headers.
_UNSAFE_CHARACTER = re.compile(r'[\x00-\x1f"\x7f]')
_QUOTED_OPAQUE = re.compile(r'"([^\x00-\x1f"\x7f]*)"')
_UNQUOTED_OPAQUE = re.compile(r'[^\x00-\x20",\x7f]+')
_VALID_ASCII_STRONG_TAG = re.compile(r'"[\x21\x23-\x7e]*"')


def _fits_checkpoint(value: str) -> bool:
    """True if *value* is short enough and has a byte representation.

    ``surrogateescape`` covers clients such as aiohttp, which decode invalid
    UTF-8 header bytes to lone surrogates.
    """
    try:
        return len(value.encode("utf-8", "surrogateescape")) <= _MAX_TAG_BYTES
    except UnicodeEncodeError:
        return False


def _split_weak_prefix(value: str) -> tuple[bool, str]:
    """Strip ``W/`` / ``w/`` and liberal OWS before the tag payload."""
    if value.casefold().startswith("w/"):
        return True, value[2:].lstrip()
    return False, value


# ─── Public model ───


@final
@dataclass(frozen=True, slots=True, eq=False)
class EntityTag:
    """Immutable HTTP entity-tag with explicit weak / wildcard discrimination.

    ``opaque_tag is None`` means absent (no validator). Otherwise ``opaque_tag`` is the
    opaque string inside the RFC grammar (possibly ``""`` for ``ETag: ""``).

    Use :meth:`parse_header_value` for wire values (``ETag`` response header).
    Use :meth:`from_canonical` for pyhaul ``.ctrl`` TLV UTF-8 payloads.

    Instances compare equal by ``(opaque_tag, is_weak, is_wildcard)`` only.
    """

    opaque_tag: str | None
    is_weak: bool
    is_wildcard: bool
    raw_value: str

    def __post_init__(self) -> None:
        """Validate invariants for wildcard vs absent vs weak-strong tags."""
        if self.is_wildcard:
            if self.opaque_tag != "*" or self.is_weak:
                msg = "wildcard entity-tag requires opaque_tag='*' and is_weak=False"
                raise ValueError(msg)
            return
        if self.opaque_tag is None:
            if self.is_weak:
                msg = "absent validator cannot be weak"
                raise ValueError(msg)
            return
        if self.opaque_tag == "" and self.is_weak:
            msg = "weak validator requires a non-empty opaque_tag"
            raise ValueError(msg)
        if _UNSAFE_CHARACTER.search(self.opaque_tag):
            msg = "opaque_tag cannot contain a double quote or control character"
            raise ValueError(msg)

    @classmethod
    def parse_header_value(cls, raw: str) -> EntityTag:
        """Parse an ``ETag`` / ``If-Match`` style field-value fragment.

        Accepts RFC ``entity-tag`` and liberal unquoted tokens. A strong empty
        quoted opaque (``""``) is valid grammar and preserved on the instance
        (including :attr:`raw_value`). ``W/""`` yields :data:`EMPTY_ETAG` because weak
        validators require a non-empty opaque here. Malformed input, and input over
        1,024 bytes, yields :data:`EMPTY_ETAG`. Whitespace-only → :data:`EMPTY_ETAG`.
        """
        stripped = raw.strip()
        if not stripped or not _fits_checkpoint(stripped):
            return EMPTY_ETAG

        if stripped == "*":
            return cls(
                opaque_tag="*",
                is_weak=False,
                is_wildcard=True,
                raw_value=raw,
            )

        weak, body = _split_weak_prefix(stripped)
        if quoted := _QUOTED_OPAQUE.fullmatch(body):
            opaque = quoted[1]
        elif _UNQUOTED_OPAQUE.fullmatch(body):
            opaque = body
        else:
            return EMPTY_ETAG

        if weak and not opaque:
            return EMPTY_ETAG

        return cls(
            opaque_tag=opaque,
            is_weak=weak,
            is_wildcard=False,
            raw_value=raw,
        )

    @classmethod
    def from_canonical(cls, value: str) -> EntityTag:
        """Rebuild from text stored by :meth:`to_canonical`.

        Follows the same rules as :meth:`parse_header_value`.
        """
        stripped = value.strip()
        if not stripped:
            return EMPTY_ETAG
        return cls.parse_header_value(stripped)

    def __bool__(self) -> bool:
        """True when this tag is present (wildcard or any opaque, including empty)."""
        return self.is_wildcard or self.opaque_tag is not None

    def __eq__(self, other: object) -> bool:
        """Equality by semantic triple; :attr:`raw_value` is ignored."""
        if not isinstance(other, EntityTag):
            return NotImplemented
        return (
            self.opaque_tag == other.opaque_tag
            and self.is_weak == other.is_weak
            and self.is_wildcard == other.is_wildcard
        )

    def __hash__(self) -> int:
        """Hash matches :meth:`__eq__` (semantic triple only)."""
        return hash((self.opaque_tag, self.is_weak, self.is_wildcard))

    def __repr__(self) -> str:
        """Debug representation without :attr:`raw_value` (can be large)."""
        return (
            f"{type(self).__name__}(opaque_tag={self.opaque_tag!r}, "
            f"is_weak={self.is_weak}, is_wildcard={self.is_wildcard})"
        )

    def __str__(self) -> str:
        """Canonical HTTP ``entity-tag`` field-value (empty when absent)."""
        return self.to_http_field_value()

    # --- Semantics (RFC 9110 §8.8.3 strong / weak comparison) ---

    def strong_equals(self, other: object) -> bool:
        """Strong comparison: both strong validators and opaque_tags byte-equal."""
        if not isinstance(other, EntityTag):
            return False
        if not self or not other:
            return False
        if self.is_wildcard or other.is_wildcard:
            return False
        if self.is_weak or other.is_weak:
            return False
        so, oo = self.opaque_tag, other.opaque_tag
        if so is None or oo is None:
            return False
        return so == oo

    def weak_equals(self, other: object) -> bool:
        """Weak comparison: opaque_tags equal; weak/strong flags ignored (wildcards excluded)."""
        if not isinstance(other, EntityTag):
            return False
        if not self or not other:
            return False
        if self.is_wildcard or other.is_wildcard:
            return False
        so, oo = self.opaque_tag, other.opaque_tag
        if so is None or oo is None:
            return False
        return so == oo

    @property
    def usable_for_byte_range_precondition(self) -> bool:
        """True if ``If-Range`` can carry this tag exactly as the server sent it.

        Requires a strong tag that was quoted and is valid ASCII. Unquoted tags
        are invalid in ``If-Range``, and HTTP clients disagree on how to encode
        non-ASCII ones.
        """
        return not self._is_unquoted and _VALID_ASCII_STRONG_TAG.fullmatch(self.to_http_field_value()) is not None

    @property
    def _is_unquoted(self) -> bool:
        """True if the server sent this tag without quotes."""
        return bool(self.opaque_tag) and self.raw_value.strip().endswith(self.opaque_tag or "")

    # --- Serialization ---

    def to_http_field_value(self) -> str:
        """RFC ``entity-tag`` for outbound headers (``If-Range``, ``If-Match``, …)."""
        if self.opaque_tag is None:
            return ""
        if self.is_wildcard:
            return "*"
        if self.is_weak:
            return f'W/"{self.opaque_tag}"'
        return f'"{self.opaque_tag}"'

    def to_canonical(self) -> str:
        """Text for the ``.part.ctrl`` ETag field (or ``""`` when absent).

        Same as :meth:`to_http_field_value`, but without quotes if the server
        sent none, so that :meth:`from_canonical` restores that fact.
        """
        if self._is_unquoted:
            return f"W/{self.opaque_tag}" if self.is_weak else str(self.opaque_tag)
        return self.to_http_field_value()


EMPTY_ETAG: Final[EntityTag] = EntityTag(
    opaque_tag=None,
    is_weak=False,
    is_wildcard=False,
    raw_value="",
)

# Public alias; part of the stable API.
ETag = EntityTag


def parse_etag(raw: object) -> EntityTag:
    """Backward-compatible wrapper around :meth:`EntityTag.parse_header_value`.

    Non-string raises :class:`TypeError`.
    """
    if not isinstance(raw, str):
        raise TypeError(f"etag must be str, got {type(raw).__name__}")
    return EntityTag.parse_header_value(raw)


def format_entity_tag_for_http_header(etag: EntityTag) -> str:
    """Serialize for merged request headers; absent tags yield ``""``."""
    return etag.to_http_field_value()


def is_weak_validator(etag: EntityTag) -> bool:
    """True if *etag* is a weak validator (``W/…``).

    Weak validators are not used for byte-range preconditioning in pyhaul.
    """
    return bool(etag) and etag.is_weak
