"""Stage 3 — Transcribe reel audio locally.

Runs entirely on-device (no API, no upload). Two backends (see
config.TRANSCRIBE_BACKEND):

  * "mlx"            — Apple MLX, runs on the Neural Engine / GPU. 5-10x faster
                       on M-series and the right choice for large libraries.
  * "faster-whisper" — CTranslate2, CPU-only. Portable fallback but slow at scale.

Both decode the mp4 directly (bundled ffmpeg), so there's no separate
audio-extraction step. Music-only / speechless reels yield an empty transcript
— that's fine, the categorizer falls back to the caption. Each transcript is
written back to the manifest immediately so a crash doesn't lose completed work.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import config
import manifest
from progress import Progress

# Sentinel written to the transcript cell when a reel has no detectable speech,
# so re-runs don't keep re-transcribing silent/music-only clips.
NO_SPEECH = "[no speech detected]"


class _MLXModel:
    """Thin wrapper so both backends expose the same transcribe(path) -> text."""

    def __init__(self, repo: str):
        import mlx_whisper  # imported lazily to keep startup fast

        self._mlx = mlx_whisper
        self._repo = repo

    def transcribe(self, video_path: str) -> str:
        result = self._mlx.transcribe(video_path, path_or_hf_repo=self._repo)
        return (result.get("text") or "").strip()


class _FasterWhisperModel:
    def __init__(self):
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            config.WHISPER_MODEL,
            device=config.WHISPER_DEVICE,
            compute_type=config.WHISPER_COMPUTE_TYPE,
            cpu_threads=config.WHISPER_CPU_THREADS,
        )

    def transcribe(self, video_path: str) -> str:
        segments, _info = self._model.transcribe(video_path, vad_filter=True)
        return " ".join(seg.text.strip() for seg in segments).strip()


def _load_model():
    """Load the configured transcription backend (imported lazily)."""
    backend = config.TRANSCRIBE_BACKEND
    if backend == "mlx":
        repo = config.MLX_WHISPER_REPOS[config.WHISPER_MODEL]
        print(f"Loading MLX whisper model '{config.WHISPER_MODEL}' ({repo})...")
        return _MLXModel(repo)
    if backend == "faster-whisper":
        print(
            f"Loading faster-whisper model '{config.WHISPER_MODEL}' "
            f"({config.WHISPER_DEVICE}/{config.WHISPER_COMPUTE_TYPE})..."
        )
        return _FasterWhisperModel()
    raise ValueError(f"Unknown TRANSCRIBE_BACKEND: {backend!r} (expected 'mlx' or 'faster-whisper')")


def _has_no_audio_stream(video_path: str) -> bool:
    """True when the mp4 carries no audio stream at all.

    Reels like this are common (silent screen-recordings, text-over-image
    clips). ffmpeg cannot open an audio pipe for them, so whisper *raises*
    ("Output file does not contain any stream") instead of returning empty
    text — which is a different path from the music-only case the NO_SPEECH
    sentinel was built for. Probed with ffprobe rather than matched on the
    error string, so a transient ffmpeg failure is never mistaken for silence;
    if ffprobe is missing we say False and let the real error surface.
    """
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and not probe.stdout.strip()


def _transcribe_one(model, video_path: str) -> str:
    """Return the joined transcript text for a video, or NO_SPEECH if empty."""
    try:
        text = model.transcribe(video_path).strip()
    except Exception:  # noqa: BLE001 — classified below, then re-raised
        # A reel with no audio track can never produce speech, so record the
        # sentinel instead of leaving the cell blank and re-failing the same
        # file on every future run. Any other failure is a genuine error and
        # still propagates to the caller's fail-soft handler.
        if _has_no_audio_stream(video_path):
            return NO_SPEECH
        raise
    return text if text else NO_SPEECH


def run(limit: int | None = None, force: bool = False) -> None:
    """Transcribe reels that have a video but no transcript yet.

    Args:
        limit: stop after transcribing this many reels (None = all pending).
        force: re-transcribe even if a transcript already exists.
    """
    df = manifest.load()
    if df.empty:
        print("Manifest is empty — run the fetch stage first.")
        return

    # Rows needing transcription: live (not soft-deleted), have a video file,
    # missing transcript. Deleted reels are skipped so they don't consume ANE
    # time — they'll never be classified or exported either.
    pending = []
    for idx, row in df.iterrows():
        if manifest.is_deleted(row.get("deleted")):
            continue
        if not force and not manifest.is_empty(row["transcript"]):
            continue
        video_path = row["video_path"]
        if manifest.is_empty(video_path) or not Path(video_path).exists():
            continue
        pending.append(idx)

    if not pending:
        print("Nothing to transcribe — all reels already have transcripts.")
        return
    if limit is not None:
        pending = pending[:limit]

    print(f"{len(pending)} reel(s) to transcribe (backend: {config.TRANSCRIBE_BACKEND}).")
    model = _load_model()
    prog = Progress(len(pending), unit="reel")
    for idx in pending:
        shortcode = df.at[idx, "shortcode"]
        video_path = df.at[idx, "video_path"]
        prog.start(f"transcribing {shortcode}...")
        try:
            text = _transcribe_one(model, video_path)
        except Exception as exc:  # noqa: BLE001 — skip a bad file, keep going
            prog.fail(str(exc))
            continue
        df.at[idx, "transcript"] = text
        manifest.save(df)  # checkpoint after every reel
        note = "(no speech)" if text == NO_SPEECH else f"({len(text)} chars)"
        prog.done(note)

    prog.summary()
    print(f"Transcripts written to {config.CSV_PATH}.")


if __name__ == "__main__":
    run()
