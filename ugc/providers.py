"""Paid model calls, behind small functions so a provider can be swapped in one place.

LLM: Anthropic. Avatar image and talking head: fal.ai (one key for both). SDKs are imported
lazily, so the offline parts (lint, storyboard, stitch, demo) need neither keys nor SDKs.
"""
from __future__ import annotations

import os
import urllib.request
from pathlib import Path

SCRIPT_MODEL = "claude-sonnet-5-5"
AVATAR_MODEL = "fal-ai/flux/dev"
TALKING_HEAD_MODEL = "fal-ai/bytedance/omnihuman/v1.5"


def _need(var: str, stage: str) -> None:
    if not os.environ.get(var):
        raise SystemExit(f"Set {var} for the {stage} stage.")


def _answer(msg, max_tokens: int) -> str:
    """The text of a reply. Newer models can put thinking blocks before it, and that
    thinking counts toward max_tokens, so a low limit can end a reply before any text."""
    if msg.stop_reason == "max_tokens":
        raise ValueError(f"The model's reply was cut off at max_tokens={max_tokens} (thinking counts toward it). Raise the limit.")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if msg.stop_reason == "refusal" or not text:
        raise ValueError(f"The model gave no usable answer (stop_reason: {msg.stop_reason}).")
    return text


def complete(system: str, user: str, max_tokens: int = 16000) -> str:
    _need("ANTHROPIC_API_KEY", "script")
    import anthropic

    msg = anthropic.Anthropic().messages.create(
        model=SCRIPT_MODEL, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": user}])
    return _answer(msg, max_tokens)


def _download(url: str, out: Path) -> Path:
    with urllib.request.urlopen(url, timeout=300) as r:
        out.write_bytes(r.read())
    return out


def avatar(prompt: str, out: Path) -> Path:
    """A photoreal 9:16 creator portrait: phone-camera look, not a studio headshot."""
    _need("FAL_KEY", "avatar")
    import fal_client

    res = fal_client.subscribe(AVATAR_MODEL, arguments={
        "prompt": prompt, "image_size": {"width": 1080, "height": 1920}, "num_images": 1})
    return _download(res["images"][0]["url"], out)


def talking_head(image: Path, audio: Path, out: Path) -> Path:
    """Lip-synced video of the avatar speaking the voice track, the expensive call."""
    _need("FAL_KEY", "video")
    import fal_client

    res = fal_client.subscribe(TALKING_HEAD_MODEL, arguments={
        "image_url": fal_client.upload_file(str(image)),
        "audio_url": fal_client.upload_file(str(audio)),
    })
    return _download(res["video"]["url"], out)
