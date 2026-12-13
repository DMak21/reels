"""Stage 7 — Import manual category labels from the gallery back into the manifest.

The HTML gallery lets you hand-assign a category to reels the classifier left as
Insufficient Context / Uncategorized, and export those picks as a CSV
(output/reel_labels.csv by default). This stage reads that CSV and writes the
chosen category (with confidence 1.0, marking it human-verified) back into the
manifest, keyed by shortcode. Uses the merge-safe save, so it's safe to run
alongside other stages.
"""
from __future__ import annotations

import csv
import sys

import config
import manifest


def run(limit: int | None = None, force: bool = False, labels_path=None) -> None:
    """Apply manual labels from a (shortcode,category) CSV to the manifest."""
    path = labels_path or config.LABELS_PATH
    if not path.exists():
        sys.exit(
            f"No labels file at {path}.\n"
            "  Export one from the gallery: open output/reels.html, assign "
            "categories in the player, then click 'Export labels CSV' and save "
            f"it to {path}."
        )

    df = manifest.load()
    by_shortcode = {str(sc): idx for idx, sc in df["shortcode"].items()}

    applied, unknown, unchanged = 0, [], 0
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            sc = (row.get("shortcode") or "").strip()
            category = (row.get("category") or "").strip()
            if not sc or not category:
                continue
            idx = by_shortcode.get(sc)
            if idx is None:
                unknown.append(sc)
                continue
            if df.at[idx, "category"] == category:
                unchanged += 1
                continue
            df.at[idx, "category"] = category
            df.at[idx, "confidence"] = "1.0"  # human-assigned = fully confident
            applied += 1

    if applied:
        manifest.save(df)
    print(f"Applied {applied} manual label(s); {unchanged} already matched.")
    if unknown:
        print(f"  ! {len(unknown)} shortcode(s) not found in manifest: {unknown[:5]}")
    print(f"Manifest updated at {config.CSV_PATH}." if applied else "No changes written.")


if __name__ == "__main__":
    run()
