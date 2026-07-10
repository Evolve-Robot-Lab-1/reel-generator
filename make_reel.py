#!/usr/bin/env python3
"""Export a dual-camera clip as a 9:16 reel styled like a reference Instagram reel."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

from video_fetch_server import (  # noqa: E402
    build_instagram_caption,
    extract_audio_clip,
    transcribe_with_google_chunks,
)

OUT_W = 1080
OUT_H = 1920
HIGHLIGHT_WORDS = {
    "robotics",
    "technology",
    "science",
    "journey",
    "chennai",
    "problem",
    "film",
    "dev",
    "pravin",
    "pandian",
}


def probe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    ).strip()
    try:
        value = float(out)
        if value > 1:
            return value
    except ValueError:
        pass

    decode = subprocess.run(
        ["ffmpeg", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    matches = re.findall(r"time=(\d+:\d+:\d+(?:\.\d+)?)", decode.stderr)
    if matches:
        stamp = matches[-1]
        parts = stamp.split(":")
        h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
        return h * 3600 + m * 60 + s
    return 49.0


def transcribe_source(source: Path, duration: float) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        audio_path = Path(tmp) / "audio.wav"
        extract_audio_clip(source, audio_path, 0.0, duration)
        result = transcribe_with_google_chunks(audio_path)
        result["engine"] = "google"
        if not result["segments"]:
            raise RuntimeError("Could not transcribe audio.")
        return result


def crop_filter(camera: str) -> str:
    # Dual-cam source is 1280x480 side-by-side.
    half_w = 640
    crop_w = 270  # 9:16 from 480px height
    if camera == "left":
        crop_x = (half_w - crop_w) // 2
    elif camera == "right":
        crop_x = half_w + (half_w - crop_w) // 2
    else:
        crop_x = (1280 - crop_w) // 2
    return (
        f"crop={crop_w}:480:{crop_x}:0,"
        f"scale={OUT_W}:{OUT_H}:flags=lanczos,"
        "eq=brightness=-0.04:contrast=1.12:saturation=1.08,"
        "colorbalance=rs=0.05:gs=0.02:bs=-0.03"
    )


def pick_highlight(text: str) -> str | None:
    words = re.findall(r"[A-Za-z0-9']+", text)
    if not words:
        return None
    for word in words:
        low = word.lower()
        if low in HIGHLIGHT_WORDS:
            return word
    return max(words, key=len)


def styled_line(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    highlight = pick_highlight(text)
    upper = text.upper()
    if not highlight:
        return upper
    pattern = re.compile(re.escape(highlight), re.IGNORECASE)
    parts = []
    last = 0
    for match in pattern.finditer(text):
        before = text[last : match.start()].upper()
        if before:
            parts.append(before)
        parts.append(f"{{\\c&H00FF00&}}{match.group(0).upper()}{{\\c&HFFFFFF&}}")
        last = match.end()
    tail = text[last:].upper()
    if tail:
        parts.append(tail)
    return "".join(parts) if parts else upper


def write_ass(segments: list[dict], ass_path: Path) -> None:
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Reel,Arial Black,58,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,4,1,2,60,60,220,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]

    def ts(seconds: float) -> str:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        return f"{h:d}:{m:02d}:{s:05.2f}"

    for seg in segments:
        text = styled_line(seg.get("text", ""))
        if not text:
            continue
        start = float(seg["start"])
        end = float(seg["end"])
        if end <= start:
            end = start + 1.5
        lines.append(
            f"Dialogue: 0,{ts(start)},{ts(end)},Reel,,0,0,0,,{text}\n"
        )

    ass_path.write_text("".join(lines), encoding="utf-8")


def normalize_source(source: Path, duration: float, tmp_dir: Path) -> Path:
    """Fix MediaRecorder WebM timestamps before styling."""
    normalized = tmp_dir / "normalized_30fps.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-fflags",
        "+genpts",
        "-i",
        str(source),
        "-t",
        f"{duration:.3f}",
        "-an",
        "-vf",
        "fps=30",
        "-r",
        "30",
        "-vsync",
        "cfr",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        str(normalized),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return normalized


def render_reel(
    source: Path,
    output: Path,
    camera: str,
    duration: float,
    ass_path: Path,
    tmp_dir: Path,
) -> None:
    normalized = normalize_source(source, duration, tmp_dir)
    ass_escaped = str(ass_path).replace(":", r"\:").replace("'", r"\'")
    vf = f"{crop_filter(camera)},ass='{ass_escaped}'"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(normalized),
        "-i",
        str(source),
        "-t",
        f"{duration:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0?",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(output),
    ]
    subprocess.run(cmd, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Make a styled Instagram reel from dual-camera clip.")
    parser.add_argument(
        "--source",
        type=Path,
        default=APP_DIR / "samples" / "dual-camera-clip.webm",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=APP_DIR / "samples" / "my-reel-output.mp4",
    )
    parser.add_argument("--camera", choices=["left", "right", "center"], default="right")
    parser.add_argument("--max-duration", type=float, default=90.0)
    args = parser.parse_args()

    if not args.source.exists():
        raise SystemExit(f"Source not found: {args.source}")

    duration = min(probe_duration(args.source), args.max_duration)
    print(f"Source: {args.source}")
    print(f"Duration: {duration:.1f}s | Camera: {args.camera}")

    print("Transcribing speech...")
    transcript = transcribe_source(args.source, duration)
    segments = transcript.get("segments", [])
    print(f"Captions: {len(segments)} segments ({transcript.get('engine', 'unknown')})")

    caption_meta = build_instagram_caption(transcript.get("transcript", ""))
    caption_path = args.output.with_suffix(".caption.txt")
    caption_path.write_text(caption_meta.get("caption", ""), encoding="utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        ass_path = Path(tmp) / "captions.ass"
        write_ass(segments, ass_path)
        print(f"Rendering reel -> {args.output}")
        render_reel(args.source, args.output, args.camera, duration, ass_path, Path(tmp))

    print(f"Caption saved -> {caption_path}")
    print("Done.")


if __name__ == "__main__":
    main()
