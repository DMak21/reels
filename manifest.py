"""Helpers for reading/writing the master reels.csv manifest.

The manifest is the single source of truth that flows through every stage.
Each stage loads it, fills the columns it owns, and writes it back — which is
what makes the pipeline resumable without a database.

Saves are **merge-safe and cross-process safe**: save() reloads the on-disk
manifest under a file lock and merges the in-memory frame's non-empty cells on
top of it, so two stages running at once (e.g. `fetch` and `transcribe`) never
clobber each other's columns or drop each other's rows. This lets independent
stages run concurrently against the same manifest.
"""
from __future__ import annotations

import contextlib
import fcntl

import pandas as pd

import config

# Lockfile guarding the read-merge-write in save(). Sits next to the manifest.
_LOCK_PATH = config.DATA_DIR / "reels.csv.lock"


@contextlib.contextmanager
def _file_lock():
    """Exclusive inter-process lock around a manifest read-merge-write."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(_LOCK_PATH, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """Return df with all expected columns present and empties as NA.

    Treating "" as NA lets combine_first below give precedence to *non-empty*
    cells rather than any present cell.
    """
    df = df.copy()
    for col in config.CSV_COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA
    df = df[config.CSV_COLUMNS].astype("string")
    return df.replace("", pd.NA)


def load() -> pd.DataFrame:
    """Load the manifest, or return an empty frame with the right columns."""
    if config.CSV_PATH.exists():
        df = pd.read_csv(config.CSV_PATH, dtype=str)
        # Ensure every expected column exists (schema may have grown).
        for col in config.CSV_COLUMNS:
            if col not in df.columns:
                df[col] = pd.NA
        return df[config.CSV_COLUMNS]
    return pd.DataFrame(columns=config.CSV_COLUMNS)


def save(df: pd.DataFrame) -> None:
    """Merge the in-memory frame onto the on-disk manifest and persist atomically.

    Under a file lock: reload the current on-disk manifest, overlay this frame's
    non-empty cells (keyed by shortcode), preserving on-disk rows/cells this
    process never saw, then write atomically (temp file + replace). Row order is
    preserved: this frame's reels first (in order), then any disk-only reels.
    """
    with _file_lock():
        mem = _normalize(df).set_index("shortcode")
        if config.CSV_PATH.exists():
            disk = _normalize(pd.read_csv(config.CSV_PATH, dtype=str)).set_index("shortcode")
            # mem's non-empty (non-NA) cells win; disk fills the rest, and
            # disk-only rows are kept via the unioned index.
            merged = mem.combine_first(disk)
            order = list(mem.index) + [s for s in disk.index if s not in set(mem.index)]
            merged = merged.reindex(order)
        else:
            merged = mem

        out = merged.reset_index()[config.CSV_COLUMNS]
        tmp = config.CSV_PATH.with_suffix(".csv.tmp")
        out.to_csv(tmp, index=False)
        tmp.replace(config.CSV_PATH)


def upsert(df: pd.DataFrame, record: dict) -> pd.DataFrame:
    """Insert a new reel row or update an existing one, keyed by shortcode.

    Only non-empty values in `record` overwrite existing values, so a fetch
    re-run won't clobber transcripts/categories already filled by later stages.
    """
    shortcode = record["shortcode"]
    mask = df["shortcode"] == shortcode
    if mask.any():
        idx = df.index[mask][0]
        for key, value in record.items():
            if value is not None and value != "":
                df.at[idx, key] = value
    else:
        row = {col: record.get(col, pd.NA) for col in config.CSV_COLUMNS}
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    return df


def video_file(row) -> "Path | None":
    """The reel's mp4 on disk, or None — use this, not Path(row["video_path"]).

    `video_path` is stored ABSOLUTE, so moving the project folder strands every
    row: the old path no longer exists even though the file sits right there in
    data/videos. That once made `web` prune its whole video farm (and would have
    made `web --upload --delete` empty the R2 bucket). The stored path is tried
    first; failing that, the file is looked up by name in config.VIDEO_DIR,
    where both fetch stages always write it.
    """
    from pathlib import Path

    raw = row.get("video_path") if hasattr(row, "get") else None
    if is_empty(raw):
        return None
    stored = Path(str(raw))
    if stored.exists():
        return stored
    local = config.VIDEO_DIR / stored.name
    return local if local.exists() else None


def is_empty(value) -> bool:
    """True if a cell is missing/blank (handles NaN, None, '')."""
    return value is None or (isinstance(value, float) and pd.isna(value)) or \
        (isinstance(value, str) and value.strip() == "") or pd.isna(value)


def is_deleted(value) -> bool:
    """True if a `deleted` cell marks the reel as soft-deleted.

    Blank counts as live: rows written before the column existed have no value.
    """
    return not is_empty(value) and str(value).strip() in ("1", "true", "True")


def active(df):
    """Rows that aren't soft-deleted — the default view for every stage.

    Soft-deleted reels stay in the manifest (and keep their video file) so the
    deletion is reversible and `fetch` won't re-download them, but they're
    excluded from transcription, classification, export, insights, and the
    galleries. Use this instead of iterating the raw frame.
    """
    if "deleted" not in df.columns:
        return df
    return df[~df["deleted"].apply(is_deleted)]
