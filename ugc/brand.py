"""Brand profile: one TOML file per brand, so one pipeline can serve many clients."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Brand:
    slug: str
    name: str
    domain: str
    voice: str
    audience: str
    banned: list[str] = field(default_factory=list)
    competitors: list[str] = field(default_factory=list)
    # claim -> the hedge that must appear in the same line, e.g. "waterproof" -> "for everyday rain"
    hedges: dict[str, str] = field(default_factory=dict)
    disclaimers: list[str] = field(default_factory=list)
    voices: dict[str, str] = field(default_factory=dict)   # persona -> ElevenLabs voice id
    caption: dict = field(default_factory=dict)            # font, size, colours, words per chunk


def load(brands_dir: str | Path, slug: str) -> Brand:
    data = tomllib.loads((Path(brands_dir) / slug / "brand.toml").read_text())
    b, rules = data["brand"], data.get("rules", {})
    return Brand(
        slug=slug, name=b["name"], domain=b["domain"], voice=b["voice"], audience=b["audience"],
        banned=[w.lower() for w in rules.get("banned", [])],
        competitors=[c.lower() for c in rules.get("competitors", [])],
        hedges={k.lower(): v.lower() for k, v in rules.get("hedges", {}).items()},
        disclaimers=rules.get("disclaimers", []),
        voices=data.get("voices", {}),
        caption=data.get("caption", {}),
    )
