"""Stage 5 — Per-category insights, computed locally from the manifest.

No API calls: everything here is derived from data/reels.csv, so it's instant
and free. Renders the same report to the terminal and to output/insights.md.

Per category: reel count and share, top creators, date range, average
classifier confidence, and how many had usable text (caption/transcript) vs.
were music-only. Plus library-wide totals and the unmatched split
(Uncategorized / Insufficient Context) that flags taxonomy coverage.
"""
from __future__ import annotations

from collections import Counter

import config
import manifest
from transcribe import NO_SPEECH


def _mean_confidence(rows) -> float | None:
    """Average of parseable confidence values in a category's rows, or None."""
    vals = []
    for c in rows["confidence"]:
        if manifest.is_empty(c):
            continue
        try:
            vals.append(float(c))
        except (TypeError, ValueError):
            continue
    return sum(vals) / len(vals) if vals else None


def _has_text(row) -> bool:
    """True if the reel carried real signal (a caption or actual speech)."""
    caption = row.get("caption", "")
    transcript = row.get("transcript", "")
    has_caption = not manifest.is_empty(caption)
    has_speech = not manifest.is_empty(transcript) and str(transcript).strip() != NO_SPEECH
    return has_caption or has_speech


def _date_range(rows) -> str:
    """Min–max of the date_utc column (dates only), or '' if none present."""
    dates = sorted(d[:10] for d in rows["date_utc"] if not manifest.is_empty(d))
    if not dates:
        return ""
    return dates[0] if dates[0] == dates[-1] else f"{dates[0]} … {dates[-1]}"


def _category_block(name: str, rows, total: int) -> list[str]:
    """Render one category's stats as a list of markdown lines."""
    n = len(rows)
    share = 100 * n / total if total else 0
    top_creators = Counter(
        r for r in rows["owner_username"] if not manifest.is_empty(r)
    ).most_common(3)
    creators = ", ".join(f"@{name} ({c})" for name, c in top_creators) or "—"
    conf = _mean_confidence(rows)
    conf_str = f"{conf:.2f}" if conf is not None else "—"
    with_text = sum(1 for _, row in rows.iterrows() if _has_text(row))
    span = _date_range(rows)

    lines = [
        f"### {name} — {n} reel(s) ({share:.0f}%)",
        f"- Top creators: {creators}",
        f"- Avg confidence: {conf_str}",
        f"- With caption/speech: {with_text}/{n}",
    ]
    if span:
        lines.append(f"- Saved: {span}")
    lines.append("")
    return lines


def build_report(df) -> str:
    """Return the full insights report as a markdown string."""
    total = len(df)
    lines = ["# Saved Reels — Category Insights", "", f"**{total} reel(s) total.**", ""]

    counts = Counter(
        c if not manifest.is_empty(c) else "(unclassified)" for c in df["category"]
    )

    # Order: real categories by size (desc), then the fallbacks, then unclassified.
    fallbacks = [config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL, "(unclassified)"]
    real = [(name, c) for name, c in counts.most_common() if name not in fallbacks]

    lines.append("## Overview")
    for name, c in real:
        lines.append(f"- **{name}**: {c} ({100 * c / total:.0f}%)")
    for name in fallbacks:
        if counts.get(name):
            c = counts[name]
            lines.append(f"- _{name}_: {c} ({100 * c / total:.0f}%)")
    lines.append("")

    lines.append("## By category")
    lines.append("")
    for name, _ in real:
        rows = df[df["category"] == name]
        lines.extend(_category_block(name, rows, total))

    return "\n".join(lines)


def run(limit: int | None = None, force: bool = False) -> None:
    """CLI entrypoint for the `insights` stage (limit/force accepted, unused)."""
    df = manifest.load()
    if df.empty:
        print("Manifest is empty — run the pipeline first.")
        return
    df = manifest.active(df)  # soft-deleted reels don't count toward any category
    if df.empty:
        print("Every reel is soft-deleted — nothing to report.")
        return
    if df["category"].apply(manifest.is_empty).all():
        print("No reels are categorized yet — run the categorize stage first.")
        return

    report = build_report(df)
    print(report)

    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config.INSIGHTS_PATH.write_text(report)
    print(f"\nInsights written to {config.INSIGHTS_PATH}.")


if __name__ == "__main__":
    run()
