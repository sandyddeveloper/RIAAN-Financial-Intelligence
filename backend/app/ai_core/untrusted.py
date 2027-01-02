"""Untrusted content boundary wrapper with strict XML/HTML escaping (Stage B3)."""

from __future__ import annotations

import html
import re

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _escape_attr(value: str) -> str:
    cleaned = _CONTROL_CHAR_RE.sub("", value)
    return html.escape(cleaned, quote=True)


def wrap_untrusted_data(
    content: str,
    *,
    source: str,
    evidence_code: str | None = None,
    extra_attrs: dict[str, str] | None = None,
) -> str:
    """Wrap untrusted tool/skill/memory text so embedded closing tags cannot escape."""
    attrs: list[str] = [f'source="{_escape_attr(source)}"']
    if evidence_code is not None:
        attrs.append(f'evidence_code="{_escape_attr(evidence_code)}"')
    if extra_attrs:
        for key in sorted(extra_attrs.keys()):
            safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", key)
            attrs.append(f'{safe_key}="{_escape_attr(extra_attrs[key])}"')

    cleaned_body = _CONTROL_CHAR_RE.sub("", content)
    escaped_body = html.escape(cleaned_body, quote=False)
    attr_str = " ".join(attrs)
    return f"<untrusted-data {attr_str}>\n{escaped_body}\n</untrusted-data>"
