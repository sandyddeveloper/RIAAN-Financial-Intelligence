"""On-demand SkillRegistry with symlink/traversal defense & strict frontmatter validation (Stage B3)."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from app.ai_core.errors import SkillLoadError
from app.ai_core.untrusted import wrap_untrusted_data

MAX_SKILL_FILE_BYTES = 32_768
MAX_SKILL_EXCERPT_CHARS = 4_000
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
ALLOWED_ASSET_GROUPS = frozenset(
    {"equity", "mutual_fund", "etf", "crypto", "cash", "macro", "tax"}
)


@dataclass(frozen=True)
class SkillDefinition:
    name: str
    description: str
    asset_groups: tuple[str, ...]
    body: str

    def to_untrusted_excerpt(self, *, max_chars: int = MAX_SKILL_EXCERPT_CHARS) -> str:
        excerpt = self.body[:max_chars]
        return wrap_untrusted_data(
            excerpt,
            source=f"skill:{self.name}",
            extra_attrs={"skill_name": self.name},
        )


def _read_regular_file_bounded(path: Path, *, root: Path, max_bytes: int) -> str:
    """Safely read a regular non-symlink file strictly inside ``root``."""
    # Reject symlinks along the path from root to file.
    curr = path
    while True:
        if curr.is_symlink():
            raise SkillLoadError(f"Symlink rejected in skill path: {curr.name}")
        if curr == root:
            break
        if curr.parent == curr:
            raise SkillLoadError("Skill path escaped catalog root.")
        curr = curr.parent

    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise SkillLoadError(f"Skill path escaped catalog root: {path.name}")

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        raise SkillLoadError(f"Cannot safely open skill file {path.name}.") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SkillLoadError(f"Skill path is not a regular file: {path.name}")
        with os.fdopen(fd, "rb") as f:
            raw = f.read(max_bytes + 1)
    except SkillLoadError:
        raise
    except OSError as exc:
        raise SkillLoadError(f"Failed reading skill file {path.name}.") from exc

    if len(raw) > max_bytes:
        raise SkillLoadError(f"Skill file {path.name} exceeds max bytes ({max_bytes}).")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SkillLoadError(f"Skill file {path.name} is not valid UTF-8.") from exc


def _parse_frontmatter(text: str, *, filename: str) -> tuple[dict[str, object], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError(f"Skill {filename} missing YAML frontmatter opening '---'.")
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise SkillLoadError(f"Skill {filename} missing YAML frontmatter closing '---'.")

    meta: dict[str, object] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise SkillLoadError(f"Malformed frontmatter line in {filename}: {stripped!r}")
        k, v = stripped.split(":", 1)
        key = k.strip()
        val = v.strip()
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            items = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()] if inner else []
            meta[key] = items
        else:
            meta[key] = val.strip("'\"")

    body = "\n".join(lines[end_idx + 1 :]).strip()
    if not body:
        raise SkillLoadError(f"Skill {filename} has empty markdown body.")
    return meta, body


class SkillRegistry:
    """Loads validated, untrusted-wrapped finance skills from a local directory."""

    def __init__(self, catalog_dir: Path | None = None) -> None:
        raw_dir = catalog_dir or (Path(__file__).resolve().parent / "catalog")
        for ancestor in (raw_dir, *raw_dir.parents):
            if ancestor.is_symlink():
                raise SkillLoadError("Skill catalog directory or ancestor cannot be a symlink.")
        self._root = raw_dir.resolve()
        self._skills: dict[str, SkillDefinition] = {}
        self.reload()

    def reload(self) -> None:
        if not self._root.exists() or not self._root.is_dir():
            raise SkillLoadError("Skill catalog directory does not exist.")
        loaded: dict[str, SkillDefinition] = {}
        for entry in sorted(self._root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.suffix.lower() != ".md":
                continue
            raw_text = _read_regular_file_bounded(
                entry, root=self._root, max_bytes=MAX_SKILL_FILE_BYTES
            )
            meta, body = _parse_frontmatter(raw_text, filename=entry.name)

            name = meta.get("name")
            desc = meta.get("description")
            groups = meta.get("asset_groups")
            if not isinstance(name, str) or not _SLUG_RE.fullmatch(name):
                raise SkillLoadError(f"Invalid skill slug name in {entry.name}: {name!r}")
            if not isinstance(desc, str) or not desc.strip():
                raise SkillLoadError(f"Skill {entry.name} requires a non-empty description.")
            if not isinstance(groups, list) or not groups or not all(
                isinstance(g, str) for g in groups
            ):
                raise SkillLoadError(f"Skill {entry.name} requires a non-empty asset_groups list.")
            bad_groups = [g for g in groups if g not in ALLOWED_ASSET_GROUPS]
            if bad_groups:
                raise SkillLoadError(
                    f"Skill {entry.name} contains unsupported asset_groups: {bad_groups}"
                )
            if name in loaded:
                raise SkillLoadError(f"Duplicate skill name detected: {name!r}")

            loaded[name] = SkillDefinition(
                name=name,
                description=desc.strip(),
                asset_groups=tuple(groups),
                body=body,
            )
        self._skills = loaded

    def get(self, name: str) -> SkillDefinition | None:
        return self._skills.get(name)

    def list_names(self) -> list[str]:
        return sorted(self._skills.keys())

    def select_for_asset_groups(
        self, asset_groups: set[str], *, limit: int = 2
    ) -> list[SkillDefinition]:
        matched = [
            s
            for s in self._skills.values()
            if any(g in asset_groups for g in s.asset_groups)
        ]
        matched.sort(key=lambda s: s.name)
        return matched[: max(0, limit)]
