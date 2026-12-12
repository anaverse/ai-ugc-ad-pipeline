"""Stitch stage: ffmpeg only, so the final assembly is free, fast and deterministic.

Commands are built as argument lists by pure functions (tested), then run. Every
intermediate is a file in the job folder, so a bad cut can be inspected and re-run alone.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

W, H, FPS = 1080, 1920, 30
FILL = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1"


def ffmpeg_bin() -> str:
    """An ffmpeg built with libass, needed to burn captions. Homebrew's default build lacks it."""
    candidates = [os.environ.get("FFMPEG"), "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", shutil.which("ffmpeg")]
    for c in filter(None, candidates):
        try:
            filters = subprocess.run([c, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        except OSError:
            continue
        if " ass " in filters:
            return c
    raise SystemExit("Need an ffmpeg with libass for captions (macOS: brew install ffmpeg-full; or set FFMPEG=...).")


def kenburns(image: str, seconds: float, out: str, zoom_in: bool = True) -> list[str]:
    """A slow push on a product photo. Upscale first so the zoom doesn't stair-step."""
    frames = max(1, round(seconds * FPS))
    z = "min(zoom+0.0009,1.12)" if zoom_in else "if(eq(on,0),1.12,max(zoom-0.0009,1.0))"
    vf = (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
          f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},setsar=1")
    return ["-y", "-loop", "1", "-i", image, "-vf", vf, "-frames:v", str(frames), "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", out]


def cut(video: str, start: float, seconds: float, out: str) -> list[str]:
    return ["-y", "-ss", f"{start:.3f}", "-i", video, "-t", f"{seconds:.3f}", "-vf", f"{FILL},fps={FPS}",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", out]


def concat_quote(path: str) -> str:
    """Quote a path for ffmpeg's concat-file grammar: inside single quotes, a quote is written
    as '\\''. A line break can't be represented at all (pipeline.run refuses such a job folder up front)."""
    if "\n" in path or "\r" in path:
        raise ValueError(f"path contains a line break, which ffmpeg's concat list can't hold: {path!r}")
    return "'" + path.replace("'", "'\\''") + "'"


def concat_list(parts: list[str]) -> str:
    return "".join(f"file {concat_quote(str(Path(p).resolve()))}\n" for p in parts)


def final(base: str, audio: str, ass: str, out: str, music: str | None = None) -> list[str]:
    """Burn captions and overlays onto the cut, with the voice as the master audio track."""
    args = ["-y", "-i", base, "-i", audio]
    vf = f"ass={ass}"
    if music:
        # Music sits well under the voice and fades out with the ad.
        args += ["-stream_loop", "-1", "-i", music]
        filt = (f"[0:v]{vf}[v];[2:a]volume=0.12[m];[1:a][m]amix=inputs=2:duration=first:dropout_transition=0[a]")
        return args + ["-filter_complex", filt, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                       "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out]
    return args + ["-vf", vf, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out]


def run(ffmpeg: str, args: list[str], cwd: Path | None = None) -> None:
    res = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", *args], capture_output=True, text=True, cwd=cwd)
    if res.returncode:
        raise RuntimeError(f"ffmpeg failed: {res.stderr.strip()[-800:]}")


def stitch(job_dir: Path, segs: list[dict], talking_head: str, audio: str, ass_text: str,
           music: str | None = None) -> Path:
    ff = ffmpeg_bin()
    work = job_dir / "stitch"
    work.mkdir(exist_ok=True)
    parts = []
    for i, s in enumerate(segs):
        out = str(work / f"seg_{i:02d}.mp4")
        dur = s["end"] - s["start"]
        if s["kind"] == "product":
            run(ff, kenburns(s["image"], dur, out, zoom_in=i % 2 == 0))
        else:
            # The talking head is rendered for the whole voice track, so cutting it at the
            # same timestamps keeps the lips in sync with the master audio.
            run(ff, cut(talking_head, s["start"], dur, out))
        parts.append(out)
    (work / "concat.txt").write_text(concat_list(parts))
    base = str(work / "base.mp4")
    run(ff, ["-y", "-f", "concat", "-safe", "0", "-i", str(work / "concat.txt"), "-c", "copy", base])
    (work / "captions.ass").write_text(ass_text)
    out = job_dir / "final.mp4"
    # Relative path for the ass filter: absolute paths with colons need escaping in filter args.
    run(ff, final("stitch/base.mp4", str(Path(audio).resolve()), "stitch/captions.ass", "final.mp4",
                  str(Path(music).resolve()) if music else None), cwd=job_dir)
    return out


def probe(path: str | Path) -> dict:
    ffprobe = str(Path(ffmpeg_bin()).with_name("ffprobe"))
    res = subprocess.run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return json.loads(res.stdout)
