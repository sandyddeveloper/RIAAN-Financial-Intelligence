"""Stage B3 On-Demand SkillRegistry package."""

from app.ai_core.skills.registry import (
    ALLOWED_ASSET_GROUPS,
    MAX_SKILL_EXCERPT_CHARS,
    MAX_SKILL_FILE_BYTES,
    SkillDefinition,
    SkillRegistry,
)

__all__ = [
    "ALLOWED_ASSET_GROUPS",
    "MAX_SKILL_EXCERPT_CHARS",
    "MAX_SKILL_FILE_BYTES",
    "SkillDefinition",
    "SkillRegistry",
]
