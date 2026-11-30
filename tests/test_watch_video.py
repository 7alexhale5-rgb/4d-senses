"""watch-video.py: reuse a processed video, delete regenerable media, never save a failed transcript as blank.

Run: python3 -m pytest -q tests/test_watch_video.py
"""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "watch-video.py"
spec = importlib.util.spec_from_file_location("watch_video", SCRIPT)
wv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wv)


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setattr(wv, "OUTPUT_BASE", tmp_path)
    return tmp_path


def test_a_video_with_a_report_is_not_downloaded_again(base, monkeypatch, capsys):
    url = "https://youtu.be/abc123?si=one"
    (base / "youtube-abc123").mkdir()
    (base / "youtube-abc123" / "report.md").write_text("# report")
    monkeypatch.setattr(wv, "canonical_id", lambda u: "youtube-abc123")
    monkeypatch.setattr(
        wv, "download_video", lambda *a: pytest.fail("downloaded a processed video")
    )
    monkeypatch.setattr(sys, "argv", ["watch-video.py", url])
    wv.main()
    assert "Already processed" in capsys.readouterr().out


def test_an_old_url_hash_folder_with_a_report_is_reused(base):
    url = "https://youtu.be/abc123?is=two"
    old = base / wv.get_video_id(url)
    old.mkdir()
    (old / "report.md").write_text("# old report")
    assert wv.existing_report(url, "youtube-abc123") == old / "report.md"
    assert wv.existing_report("https://youtu.be/other", "youtube-other") is None


def test_media_is_deleted_only_after_the_report(base):
    d = base / "youtube-x"
    (d / "frames").mkdir(parents=True)
    (d / "sheets").mkdir()
    (d / wv.CHUNK_DIR).mkdir()
    for name in (
        "video.mp4",
        "audio.wav",
        "audio_compressed.mp3",
        "transcript.txt",
        "transcript.json",
        "caption.txt",
        "source_url.txt",
        "frames/frame_001.jpg",
        "sheets/sheet_01.jpg",
        wv.CHUNK_DIR + "/part_000.mp3",
    ):
        (d / name).write_bytes(b"x" * 10)
    assert wv.drop_media(d) == 0  # no report yet: nothing goes
    assert (d / "video.mp4").exists()
    (d / "report.md").write_text("# report")
    assert wv.drop_media(d) == 40
    for gone in ("video.mp4", "audio.wav", "audio_compressed.mp3", wv.CHUNK_DIR):
        assert not (d / gone).exists(), gone
    for kept in (
        "report.md",
        "transcript.txt",
        "transcript.json",
        "caption.txt",
        "source_url.txt",
        "frames/frame_001.jpg",
        "sheets/sheet_01.jpg",
    ):
        assert (d / kept).exists(), kept


def _ready(base, monkeypatch):
    d = base / "youtube-y"
    d.mkdir()
    (d / "audio.wav").write_bytes(b"x" * 100)
    monkeypatch.setattr(wv, "load_env", lambda f: None)
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.setattr(wv, "_audio_parts", lambda a, o, dur: [(0.0, a)])
    return d


def test_a_groq_error_is_flagged_not_saved_blank(base, monkeypatch):
    # 11/30 03:43: a 60-minute file over Groq's size limit came back as an error and was saved as an empty transcript.
    d = _ready(base, monkeypatch)

    def refuse(path, key):
        raise wv.TranscriptionError("Groq error: Request Entity Too Large")

    monkeypatch.setattr(wv, "groq_call", refuse)
    t = wv.transcribe(d / "video.mp4", d, duration=3603)
    assert t["failed"] and "Too Large" in t["text"]
    assert (d / "transcript.txt").read_text().startswith("[transcription failed:")


def test_an_empty_answer_for_a_long_video_is_flagged(base, monkeypatch):
    d = _ready(base, monkeypatch)
    monkeypatch.setattr(wv, "groq_call", lambda p, k: {"text": "", "segments": []})
    t = wv.transcribe(d / "video.mp4", d, duration=3603)
    assert t["failed"] and "empty transcript" in t["text"]


def test_groq_call_raises_on_an_error_answer(monkeypatch, tmp_path):
    class R:
        returncode = 0
        stdout = '{"error": {"message": "Request Entity Too Large", "type": "invalid_request_error"}}'

    monkeypatch.setattr(wv.subprocess, "run", lambda *a, **k: R())
    with pytest.raises(wv.TranscriptionError, match="Too Large"):
        wv.groq_call(tmp_path / "a.mp3", "k")


def test_pieces_are_stitched_with_their_offsets():
    text, segs, words = wv.merge_chunks(
        [
            (
                0.0,
                {
                    "text": " one ",
                    "segments": [{"id": 0, "start": 1, "end": 2}],
                    "words": [{"word": "one", "start": 1, "end": 2}],
                },
            ),
            (
                600.0,
                {
                    "text": "two",
                    "segments": [{"id": 0, "start": 3, "end": 4}],
                    "words": [{"word": "two", "start": 3, "end": 4}],
                },
            ),
        ]
    )
    assert text == "one two"
    assert [s["start"] for s in segs] == [1, 603] and [s["id"] for s in segs] == [0, 1]
    assert [w["end"] for w in words] == [2, 604]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")  # test-integrity: ffmpeg is a system tool CI may lack
def test_long_audio_is_cut_into_pieces_under_the_limit(tmp_path):
    wav = tmp_path / "audio.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=900",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-acodec",
            "pcm_s16le",
            str(wav),
        ],
        check=True,
    )
    assert (
        wav.stat().st_size > wv.GROQ_LIMIT_MB * 1024 * 1024
    )  # 15 minutes of 16 kHz wav is about 29 MB
    parts = wv._audio_parts(wav, tmp_path, 900)
    assert len(parts) == 2 and parts[0][0] == 0.0 and 599 < parts[1][0] < 601
    assert all(f.stat().st_size < wv.GROQ_LIMIT_MB * 1024 * 1024 for _, f in parts)
