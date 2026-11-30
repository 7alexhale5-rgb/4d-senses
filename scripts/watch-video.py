#!/usr/bin/env python3
"""
watch-video.py — Agent Luis's 3D Video Perception Engine
Downloads, transcribes, diarizes, extracts frames, and analyzes any video URL.
ONE COMMAND. ALL SENSES.

Usage:
    python3 ~/.claude/scripts/watch-video.py <URL> [--depth shallow|normal|deep]

Depth levels:
    shallow  — transcript + 5 frames (fastest, ~10s)
    normal   — transcript + diarization + 10 frames + scene detection (default, ~30s)
    deep     — transcript + diarization + 25 frames + emotion + face detection (~60s)

Output: /tmp/video-intelligence/<video_id>/
    transcript.txt       — full transcript with timestamps
    transcript.json      — structured segments
    diarization.json     — who said what (if multi-speaker)
    frames/              — extracted key frames
    analysis.json        — scene descriptions, faces detected
    report.md            — human-readable full report
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# ── Config ──────────────────────────────────────────────
OUTPUT_BASE = Path("/tmp/video-intelligence")
GROQ_ENV = Path.home() / ".claude/secrets/groq.env"
HUME_ENV = Path.home() / ".claude/secrets/hume.env"
# Media is about 1 GB a video and is regenerable from the URL; the report, transcript, caption, frames and sheets
# are kept. Deleted once report.md is written (11/30: /tmp/video-intelligence had reached 9.1 GB).
MEDIA = ("video.mp4", "audio.wav", "audio_compressed.mp3")
CHUNK_DIR = "audio_chunks"
GROQ_LIMIT_MB = 24  # Groq Whisper refuses files over 25 MB
CHUNK_SECONDS = 600  # 10 minutes of 64 kbps mono mp3 is under 5 MB
# 480p is enough for frames, contact sheets and Gemini; full quality was 0.5 to 2 GB a video.
DOWNLOAD_FORMAT = "bv*[height<=480]+ba/b[height<=480]/b"


def load_env(env_file):
    """Load environment variables from a file."""
    if env_file.exists():
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    os.environ[key.strip()] = val.strip().strip('"').strip("'")


def get_video_id(url):
    """Generate a short ID from URL (the folder name before 11/30, still read for reuse)."""
    return hashlib.md5(url.encode()).hexdigest()[:12]


def canonical_id(url):
    """One id per video, whatever the link looks like (youtu.be, ?si=, ?is=, watch?v=): yt-dlp's extractor and id.

    Falls back to the URL hash when yt-dlp cannot read it. 11/30: one 44-minute video sat in three folders."""
    try:
        r = subprocess.run(["yt-dlp", "--skip-download", "--no-warnings", "--print", "%(extractor_key)s-%(id)s", url],
                           capture_output=True, text=True, timeout=60)
        line = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ""
        if re.fullmatch(r"[\w.-]{3,100}", line):
            return line.lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return get_video_id(url)


def existing_report(url, video_id):
    """report.md from an earlier run of the same video (new id, or the old URL-hash folder), else None."""
    for d in (OUTPUT_BASE / video_id, OUTPUT_BASE / get_video_id(url)):
        if (d / "report.md").is_file():
            return d / "report.md"
    return None


def drop_media(output_dir):
    """Delete the regenerable media once report.md exists. Returns bytes freed; does nothing without a report."""
    if not (output_dir / "report.md").is_file():
        return 0
    freed = 0
    for name in MEDIA:
        f = output_dir / name
        if f.is_file():
            freed += f.stat().st_size
            f.unlink()
    chunks = output_dir / CHUNK_DIR
    if chunks.is_dir():
        for f in chunks.iterdir():
            freed += f.stat().st_size
            f.unlink()
        chunks.rmdir()
    return freed


def _ffmpeg_timeout(seconds):
    """A time limit that grows with the video: a 60 s cap killed every run over about 20 minutes."""
    return max(120, int((seconds or 0) * 0.5) + 120)


def download_video(url, output_dir):
    """Download video with yt-dlp."""
    print("[1/6] DOWNLOADING video...")
    video_path = output_dir / "video.mp4"
    if video_path.exists():
        print("      (cached)")
        return video_path

    cmd = [
        "yt-dlp",
        "-f", DOWNLOAD_FORMAT,
        "-o", str(video_path),
        "--merge-output-format", "mp4",
        url
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)

    if not video_path.exists():
        # yt-dlp sometimes adds format suffix
        for f in output_dir.glob("video.*"):
            if f.suffix in (".mp4", ".mkv", ".webm"):
                f.rename(video_path)
                break

    if video_path.exists():
        print(f"      Downloaded: {video_path.stat().st_size / 1024 / 1024:.1f}MB")
    else:
        print(f"      ERROR: Download failed")
        print(f"      {result.stderr[-500:]}")
        sys.exit(1)

    return video_path


def get_metadata(video_path):
    """Extract video metadata with ffprobe."""
    print("[2/6] READING metadata...")
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(video_path)
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    data = json.loads(result.stdout)

    meta = {
        "duration": float(data["format"].get("duration", 0)),
        "size_mb": float(data["format"].get("size", 0)) / 1024 / 1024,
    }
    for stream in data.get("streams", []):
        if stream["codec_type"] == "video":
            meta["width"] = stream.get("width")
            meta["height"] = stream.get("height")
            meta["fps"] = stream.get("r_frame_rate", "?")
            meta["codec"] = stream.get("codec_name")
        elif stream["codec_type"] == "audio":
            meta["audio_codec"] = stream.get("codec_name")
            meta["sample_rate"] = stream.get("sample_rate")

    print(f"      {meta['duration']:.1f}s | {meta.get('width','?')}x{meta.get('height','?')} | {meta.get('fps','?')} fps")
    return meta


class TranscriptionError(Exception):
    pass


def groq_call(audio_path, api_key):
    """One Groq Whisper request. Raises TranscriptionError when the answer has no text (11/30: a 60-minute file
    over the size limit came back as an error, and the error was saved as an empty transcript)."""
    result = subprocess.run([
        "curl", "-s", "-X", "POST",
        "https://api.groq.com/openai/v1/audio/transcriptions",
        "-H", f"Authorization: Bearer {api_key}",
        "-H", "Content-Type: multipart/form-data",
        "-F", "model=whisper-large-v3",
        "-F", f"file=@{audio_path}",
        "-F", "response_format=verbose_json",
        "-F", "timestamp_granularities[]=word",
        "-F", "timestamp_granularities[]=segment",
    ], capture_output=True, text=True, timeout=300)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise TranscriptionError(f"Groq answered with no JSON (curl exit {result.returncode})")
    if not isinstance(data, dict) or "error" in data or "text" not in data:
        err = data.get("error") if isinstance(data, dict) else data
        msg = err.get("message") if isinstance(err, dict) else err
        raise TranscriptionError(f"Groq error: {str(msg)[:200]}")
    return data


def merge_chunks(parts):
    """parts: [(offset seconds, Groq answer)] -> (text, segments, words) with times moved by each offset."""
    texts, segments, words = [], [], []
    for offset, data in parts:
        texts.append(data.get("text", "").strip())
        for seg in data.get("segments", []):
            seg = dict(seg)
            seg["start"] = seg.get("start", 0) + offset
            seg["end"] = seg.get("end", 0) + offset
            seg["id"] = len(segments)
            segments.append(seg)
        for w in data.get("words", []):
            w = dict(w)
            w["start"] = w.get("start", 0) + offset
            w["end"] = w.get("end", 0) + offset
            words.append(w)
    return " ".join(t for t in texts if t), segments, words


def _duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def _audio_parts(audio_path, output_dir, duration):
    """[(offset, file)]: the file itself when it fits Groq's limit, else 10-minute mp3 pieces."""
    if audio_path.stat().st_size / 1024 / 1024 <= GROQ_LIMIT_MB:
        return [(0.0, audio_path)]
    chunks = output_dir / CHUNK_DIR
    chunks.mkdir(exist_ok=True)
    print(f"      Audio over {GROQ_LIMIT_MB}MB: cutting into {CHUNK_SECONDS // 60}-minute pieces...")
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(audio_path), "-f", "segment",
        "-segment_time", str(CHUNK_SECONDS), "-ac", "1", "-ar", "16000", "-codec:a", "libmp3lame", "-b:a", "64k",
        str(chunks / "part_%03d.mp3"),
    ], capture_output=True, timeout=_ffmpeg_timeout(duration))
    parts, offset = [], 0.0
    for f in sorted(chunks.glob("part_*.mp3")):
        parts.append((offset, f))
        offset += _duration(f)
    return parts


def transcribe(video_path, output_dir, duration=None):
    """Transcribe with Groq Whisper (fast + free); long audio in pieces; a failure is said, never saved blank."""
    print("[3/6] HEARING (Groq Whisper transcription)...")
    # Try loading from env file first, then fall back to env vars
    load_env(GROQ_ENV)
    api_key = os.environ.get("GROQ_API_KEY")

    if not api_key:
        print("      WARNING: No GROQ_API_KEY. Trying groq-transcribe CLI...")
        return transcribe_cli(video_path, output_dir)

    # Extract audio
    audio_path = output_dir / "audio.wav"
    if not audio_path.exists():
        subprocess.run([
            "ffmpeg", "-y", "-i", str(video_path),
            "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
            str(audio_path)
        ], capture_output=True, timeout=_ffmpeg_timeout(duration))

    try:
        parts = [(offset, groq_call(f, api_key)) for offset, f in _audio_parts(audio_path, output_dir, duration)]
        if not parts:
            raise TranscriptionError("no audio to send")
    except (TranscriptionError, OSError, subprocess.SubprocessError) as e:
        return _transcription_failed(output_dir, str(e))

    transcript_text, segments, words = merge_chunks(parts)
    if not transcript_text.strip() and (duration or 0) > 60:
        return _transcription_failed(output_dir, f"empty transcript for {duration / 60:.0f} minutes of audio")

    (output_dir / "transcript.txt").write_text(transcript_text)
    (output_dir / "transcript.json").write_text(json.dumps(segments, indent=2))

    # North Star: word-level timestamps for surgical editing precision
    if words:
        (output_dir / "word_timestamps.json").write_text(json.dumps(words, indent=2))
        print(f"      {len(words)} word timestamps saved")

    word_count = len(transcript_text.split())
    print(f"      {word_count} words | {len(segments)} segments | {len(words)} word timestamps | {len(parts)} piece(s)")
    return {"text": transcript_text, "segments": segments, "words": words}


def _transcription_failed(output_dir, why):
    print(f"      TRANSCRIPTION FAILED: {why}")
    text = f"[transcription failed: {why}]"
    (output_dir / "transcript.txt").write_text(text)
    return {"text": text, "segments": [], "failed": True}


def transcribe_cli(video_path, output_dir):
    """Fallback: use groq-transcribe CLI or curl."""
    audio_path = output_dir / "audio.wav"
    if not audio_path.exists():
        subprocess.run([
            "ffmpeg", "-y", "-i", str(video_path),
            "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
            str(audio_path)
        ], capture_output=True, timeout=1800)

    # Try groq-transcribe script directly
    groq_script = Path.home() / ".claude/skills/_youtube-execution/groq_transcribe.py"
    if groq_script.exists():
        result = subprocess.run(
            ["python3", str(groq_script), str(video_path)],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0:
            (output_dir / "transcript.txt").write_text(result.stdout)
            return {"text": result.stdout, "segments": []}

    print("      All transcription methods failed.")
    return {"text": "[transcription failed]", "segments": []}


def diarize(video_path, output_dir):
    """Speaker diarization with pyannote (WHO said what)."""
    print("[4/6] IDENTIFYING speakers (pyannote diarization)...")
    try:
        # Use the CLI script if available
        diarize_script = Path.home() / ".claude/scripts/diarize-audio.py"
        if diarize_script.exists():
            audio_path = output_dir / "audio.wav"
            if not audio_path.exists():
                subprocess.run([
                    "ffmpeg", "-y", "-i", str(video_path),
                    "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                    str(audio_path)
                ], capture_output=True, timeout=1800)

            result = subprocess.run(
                ["python3", str(diarize_script), str(audio_path)],
                capture_output=True, text=True, timeout=180
            )
            if result.returncode == 0:
                (output_dir / "diarization.txt").write_text(result.stdout)
                print(f"      Speaker segments saved")
                return result.stdout
            else:
                print(f"      Diarization failed: {result.stderr[:200]}")
                return None
        else:
            print("      diarize-audio.py not found. Skipping.")
            return None
    except Exception as e:
        print(f"      Diarization error: {e}")
        return None


def extract_frames(video_path, output_dir, num_frames=10, duration=None):
    """Extract evenly-spaced key frames."""
    print(f"[5/6] SEEING (extracting {num_frames} key frames)...")
    frames_dir = output_dir / "frames"
    frames_dir.mkdir(exist_ok=True)

    if duration and duration > 0:
        interval = max(1, duration / num_frames)
    else:
        interval = 3  # fallback: every 3 seconds

    # One seek per frame: a filter over the whole file hit the 60 s cap on long videos and stopped the run.
    for i in range(num_frames):
        t = i * interval + interval / 2
        if duration and t >= duration:
            break
        try:
            subprocess.run([
                "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.1f}", "-i", str(video_path),
                "-frames:v", "1", "-q:v", "2", str(frames_dir / f"frame_{i + 1:03d}.jpg")
            ], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            print(f"      frame {i + 1} timed out; skipped")

    frames = sorted(frames_dir.glob("frame_*.jpg"))
    print(f"      Extracted {len(frames)} frames")
    return frames


def contact_sheets(video_path, output_dir, fps=2, per_sheet=30, duration=None):
    """Tile every frame at `fps` into contact sheets (Alex's 2 frames/second rule)."""
    sheets_dir = output_dir / "sheets"
    sheets_dir.mkdir(exist_ok=True)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_path),
           "-vf", f"fps={fps},scale=320:-1,tile=6x{per_sheet // 6}",
           str(sheets_dir / "sheet_%02d.jpg")]
    try:
        subprocess.run(cmd, capture_output=True, timeout=_ffmpeg_timeout(duration) + 300)
    except subprocess.TimeoutExpired:
        print("      contact sheets timed out; keeping the sheets made so far")
    sheets = sorted(sheets_dir.glob("sheet_*.jpg"))
    print(f"      {len(sheets)} contact sheet(s) at {fps} fps, {per_sheet} frames each")
    return sheets


def fetch_caption(url, output_dir):
    """Save the post caption; music-only reels often carry their method in it."""
    r = subprocess.run(["yt-dlp", "--skip-download", "--print", "description", url],
                       capture_output=True, text=True, timeout=60)
    caption = r.stdout.strip() if r.returncode == 0 else ""
    if caption == "NA":
        caption = ""
    (output_dir / "caption.txt").write_text(caption)
    return caption


def detect_faces(frames, output_dir):
    """Face detection using facenet-pytorch."""
    print("      Running face detection...")
    try:
        from facenet_pytorch import MTCNN
        from PIL import Image

        mtcnn = MTCNN(keep_all=True)
        face_data = []

        for frame_path in frames:
            img = Image.open(frame_path)
            boxes, probs = mtcnn.detect(img)
            if boxes is not None:
                face_data.append({
                    "frame": frame_path.name,
                    "faces": len(boxes),
                    "confidences": [float(p) for p in probs]
                })

        (output_dir / "faces.json").write_text(json.dumps(face_data, indent=2))
        total_faces = sum(d["faces"] for d in face_data)
        print(f"      {total_faces} face detections across {len(face_data)} frames")
        return face_data
    except ImportError:
        print("      facenet-pytorch not available. Skipping face detection.")
        return []
    except Exception as e:
        print(f"      Face detection error: {e}")
        return []


def gemini_native_perception(video_path, output_dir):
    """Tier 1: Gemini 2.5 native video understanding — sees + hears simultaneously."""
    print("[GEMINI] NATIVE VIDEO PERCEPTION (Tier 1)...")
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("      No GEMINI_API_KEY or GOOGLE_API_KEY. Falling back to manual pipeline.")
        return None

    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)

        # Upload video
        print("      Uploading to Gemini...")
        video_file = genai.upload_file(path=str(video_path))
        while video_file.state.name == "PROCESSING":
            time.sleep(2)
            video_file = genai.get_file(video_file.name)

        if video_file.state.name != "ACTIVE":
            print(f"      Upload failed: {video_file.state.name}")
            return None

        print("      Analyzing with Gemini 2.5 Flash...")
        model = genai.GenerativeModel(model_name="gemini-2.5-flash")
        response = model.generate_content(
            [video_file, """Watch this entire video and report in markdown:

## Visual Scene
Describe setting, person(s), appearance, clothing, background, lighting, camera angle.

## On-Screen Text
Read ALL text overlays, captions, titles, graphics that appear.

## Transcript
Full verbatim transcript of everything said.

## Emotional Energy
Rate speaker energy (1-10). Describe tone, pace, confidence, emotion shifts.

## Content Analysis
Core message, thesis, target audience.

## Viral Elements
Hook analysis, pacing, call to action, what makes it engaging.

## Production
Shot type, editing style, subtitle/caption style, visual effects.

Be specific. Include timestamps where relevant."""],
            generation_config=genai.types.GenerationConfig(max_output_tokens=4096),
        )

        gemini_report = response.text
        (output_dir / "gemini_perception.md").write_text(gemini_report)
        print(f"      Gemini perception complete ({len(gemini_report)} chars)")

        # Cleanup uploaded file
        try:
            genai.delete_file(video_file.name)
        except Exception:
            pass

        return gemini_report
    except ImportError:
        print("      google-generativeai not installed. Falling back.")
        return None
    except Exception as e:
        print(f"      Gemini error: {e}. Falling back to manual pipeline.")
        return None


def generate_report(url, meta, transcript, diarization, frames, faces, output_dir, gemini_perception=None,
                    sheets=(), caption=""):
    """Generate human-readable report."""
    print("[6/6] GENERATING report...")

    report = f"""# Video Intelligence Report
**URL:** {url}
**Generated:** {time.strftime('%Y-%m-%d %H:%M:%S')}

## Metadata
- **Duration:** {meta['duration']:.1f}s ({meta['duration']/60:.1f} min)
- **Resolution:** {meta.get('width','?')}x{meta.get('height','?')}
- **FPS:** {meta.get('fps','?')}
- **Size:** {meta.get('size_mb',0):.1f}MB

## Transcript
{transcript.get('text', '[no transcript]')}

## Timestamped Segments
"""
    for seg in transcript.get("segments", []):
        start = seg.get("start", 0)
        end = seg.get("end", 0)
        text = seg.get("text", "")
        report += f"- [{start:.1f}s - {end:.1f}s] {text}\n"

    if diarization:
        report += f"\n## Speaker Diarization\n{diarization}\n"

    if faces:
        report += "\n## Face Detection\n"
        for f in faces:
            report += f"- {f['frame']}: {f['faces']} face(s)\n"

    if gemini_perception:
        report += f"\n## Gemini Native Perception (Tier 1 — Full 3D Vision)\n{gemini_perception}\n"

    if caption:
        report += f"\n## Caption\n{caption}\n"
    report += f"\n## Frames Extracted\n{len(frames)} frames saved to `{output_dir}/frames/`\n"
    if sheets:
        report += (f"\n## Contact Sheets (2 fps, read these)\n{len(sheets)} sheet(s) in `{output_dir}/sheets/`, "
                   "30 frames each in time order, left to right, top to bottom.\n")
    report += "\n---\n*Generated by Agent Luis 3D Vision Engine (Gemini Tier 1 + Manual Fallback)*\n"

    report_path = output_dir / "report.md"
    report_path.write_text(report)
    print(f"      Report: {report_path}")
    return report_path


def main():
    parser = argparse.ArgumentParser(description="Agent Luis 3D Video Perception Engine")
    parser.add_argument("url", help="Video URL (YouTube, Instagram, TikTok, Twitter, etc.)")
    parser.add_argument("--depth", choices=["shallow", "normal", "deep"], default="normal",
                        help="Analysis depth (default: normal)")
    parser.add_argument("--no-diarize", action="store_true", help="Skip speaker diarization")
    parser.add_argument("--no-faces", action="store_true", help="Skip face detection")
    args = parser.parse_args()

    # Setup
    video_id = canonical_id(args.url)
    done = existing_report(args.url, video_id)
    if done:
        print(f"Already processed: {done}")
        return
    output_dir = OUTPUT_BASE / video_id
    output_dir.mkdir(parents=True, exist_ok=True)

    # Save URL for reference
    (output_dir / "source_url.txt").write_text(args.url)

    print(f"\n{'='*60}")
    print(f"  AGENT LUIS — 3D VIDEO PERCEPTION ENGINE")
    print(f"  Depth: {args.depth} | ID: {video_id}")
    print(f"{'='*60}\n")

    # Depth settings
    depth_config = {
        "shallow": {"frames": 5, "diarize": False, "faces": False},
        "normal": {"frames": 10, "diarize": True, "faces": False},
        "deep": {"frames": 25, "diarize": True, "faces": True},
    }
    config = depth_config[args.depth]

    # Execute pipeline
    start = time.time()

    video_path = download_video(args.url, output_dir)
    meta = get_metadata(video_path)

    # Tier 1: Gemini native perception (sees + hears in one pass)
    gemini_perception = gemini_native_perception(video_path, output_dir)

    # Tier 2: Manual pipeline (always runs for transcript/frames — needed for downstream tools)
    transcript = transcribe(video_path, output_dir, duration=meta.get("duration"))

    diarization = None
    if config["diarize"] and not args.no_diarize:
        diarization = diarize(video_path, output_dir)

    frames = extract_frames(video_path, output_dir,
                           num_frames=config["frames"],
                           duration=meta.get("duration"))

    sheets = contact_sheets(video_path, output_dir, duration=meta.get("duration"))
    caption = fetch_caption(args.url, output_dir)

    faces = []
    if config["faces"] and not args.no_faces:
        faces = detect_faces(frames, output_dir)

    report_path = generate_report(args.url, meta, transcript, diarization, frames, faces, output_dir,
                                  gemini_perception=gemini_perception, sheets=sheets, caption=caption)

    freed = drop_media(output_dir)
    if freed:
        print(f"  Media deleted after the report: {freed / 1024 / 1024:.0f}MB freed")
    elapsed = time.time() - start
    print(f"\n{'='*60}")
    print(f"  COMPLETE in {elapsed:.1f}s")
    print(f"  Output: {output_dir}")
    print(f"  Report: {report_path}")
    print(f"  Frames: {output_dir}/frames/")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    main()
