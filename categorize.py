"""Stage 4 — Categorize reels with AWS Bedrock (Claude), two passes.

Pass A (once): send a digest of every reel's caption + transcript to a strong
model and let it *discover* a taxonomy of 8-15 categories that best fit your
library. Saved to data/categories.json.

Pass B: classify each reel into one of the discovered categories (or the
"Uncategorized" / "Insufficient Context" fallbacks) using a cheap/fast model,
in small batches. Writes category + confidence back to the manifest.

Refinement (optional, TAXONOMY_REFINE): the sampled taxonomy can miss themes
that were thin in the sample. After Pass B, if many reels are still
uncategorized, send THOSE back to the strong model for additional categories,
merge them, and reclassify only the uncategorized reels — repeating until it
converges. This self-corrects coverage gaps without re-sending the whole library.

Auth is the `dev-deepmak-static` AWS profile, region us-east-1, via the Bedrock
Converse API.
"""
from __future__ import annotations

import json
from collections import Counter

import boto3

import config
import manifest
from progress import Progress


def _client():
    """Bedrock runtime client bound to the configured profile + region."""
    session = boto3.Session(profile_name=config.AWS_PROFILE, region_name=config.AWS_REGION)
    return session.client("bedrock-runtime")


def _truncate(text: str) -> str:
    if manifest.is_empty(text):
        return ""
    text = str(text)
    return text[: config.MAX_TRANSCRIPT_CHARS]


def _reel_digest(row) -> str:
    """One-line-ish digest of a reel for prompting."""
    caption = _truncate(row.get("caption", ""))
    transcript = _truncate(row.get("transcript", ""))
    return f"@{row.get('owner_username', '')}\nCaption: {caption}\nTranscript: {transcript}"


def _converse(client, model_id: str, prompt: str, max_tokens: int = 2000) -> str:
    """Single-turn Converse call; returns the assistant's text."""
    # Note: `temperature` is deprecated/rejected by newer Claude models (e.g.
    # Sonnet 5) on Bedrock, so we omit it and rely on the model default.
    resp = client.converse(
        modelId=model_id,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": max_tokens},
    )
    # If the model hit the token ceiling mid-answer the JSON will be truncated;
    # surface that clearly instead of failing later with a confusing parse error.
    if resp.get("stopReason") == "max_tokens":
        raise ValueError(
            f"Model response was cut off at maxTokens={max_tokens}. "
            "Increase the token budget for this call."
        )
    # Newer models may emit reasoning/thinking blocks before the text block, so
    # scan all content blocks and concatenate the text ones rather than assuming
    # content[0] is the answer.
    blocks = resp["output"]["message"]["content"]
    texts = [b["text"] for b in blocks if "text" in b]
    if not texts:
        raise ValueError(f"No text block in model response: {blocks}")
    return "\n".join(texts)


def _extract_json(text: str):
    """Pull the first JSON value out of a model response (handles code fences)."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    start = min((i for i in (text.find("["), text.find("{")) if i != -1), default=-1)
    if start == -1:
        raise ValueError(f"No JSON found in model response:\n{text}")
    depth, in_str, esc = 0, False, False
    open_ch = text[start]
    close_ch = "]" if open_ch == "[" else "}"
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : i + 1])
    raise ValueError(f"Unbalanced JSON in model response:\n{text}")


# --- Pass A: discover taxonomy ------------------------------------------
def discover_taxonomy(client, df) -> list[dict]:
    """Ask the strong model to propose a category taxonomy from the reels.

    The whole sample goes in ONE prompt, so cap it at TAXONOMY_SAMPLE_SIZE to
    stay within the context window on large libraries. A deterministic,
    evenly-spaced sample keeps discovery representative without a random seed;
    classification (Pass B) still covers every reel.
    """
    sample = df
    if len(df) > config.TAXONOMY_SAMPLE_SIZE:
        step = len(df) / config.TAXONOMY_SAMPLE_SIZE
        keep = {int(i * step) for i in range(config.TAXONOMY_SAMPLE_SIZE)}
        sample = df.iloc[sorted(keep)]
        print(
            f"Sampling {len(sample)} of {len(df)} reels for taxonomy discovery "
            "(classification still covers all reels)."
        )

    digests = [f"{i + 1}. {_reel_digest(row)}" for i, (_, row) in enumerate(sample.iterrows())]
    corpus = "\n\n".join(digests)

    prompt = (
        "You are organizing a personal library of saved Instagram reels.\n"
        "Below is a numbered list of reels, each with its author, caption, and "
        "audio transcript.\n\n"
        f"Propose between {config.TAXONOMY_MIN} and {config.TAXONOMY_MAX} categories "
        "that best organize THIS specific collection. Categories must be mutually "
        "distinct, cover the whole collection, and be neither too broad nor too "
        "granular.\n\n"
        "Respond with ONLY a JSON array of objects, each like "
        '{"name": "...", "description": "..."} — no prose.\n\n'
        f"REELS:\n{corpus}"
    )
    text = _converse(client, config.TAXONOMY_MODEL, prompt, max_tokens=config.TAXONOMY_MAX_TOKENS)
    taxonomy = _extract_json(text)
    config.CATEGORIES_PATH.write_text(json.dumps(taxonomy, indent=2))
    print(f"Discovered {len(taxonomy)} categories -> {config.CATEGORIES_PATH}")
    for c in taxonomy:
        print(f"  - {c['name']}: {c['description']}")
    return taxonomy


def _load_or_discover_taxonomy(client, df, force: bool) -> list[dict]:
    if config.CATEGORIES_PATH.exists() and not force:
        taxonomy = json.loads(config.CATEGORIES_PATH.read_text())
        print(f"Using existing taxonomy ({len(taxonomy)} categories). Use --force to rediscover.")
        return taxonomy
    return discover_taxonomy(client, df)


# --- Pass B: classify ----------------------------------------------------
def _classify_batch(client, batch, category_names: list[str]) -> list[dict]:
    """Classify a batch of reels. Returns list of {index, category, confidence}."""
    items = []
    for i, (_, row) in enumerate(batch):
        items.append(f"[{i}] {_reel_digest(row)}")
    reels_text = "\n\n".join(items)
    cats = "\n".join(f"- {name}" for name in category_names)

    prompt = (
        "Classify each Instagram reel into exactly ONE of the allowed categories.\n"
        f"- If the reel is clear but none of the topic categories fit, use \"{config.UNCATEGORIZED_LABEL}\".\n"
        f"- If there is too little information to decide what the reel is about "
        f"(e.g. no caption and no transcript), use \"{config.INSUFFICIENT_LABEL}\" "
        "rather than guessing.\n\n"
        f"ALLOWED CATEGORIES:\n{cats}\n"
        f"- {config.UNCATEGORIZED_LABEL}\n- {config.INSUFFICIENT_LABEL}\n\n"
        "For each reel return its index, the chosen category (must match exactly "
        "one allowed name), and a confidence between 0 and 1.\n"
        'Respond with ONLY a JSON array like '
        '[{"index": 0, "category": "...", "confidence": 0.9}] — no prose.\n\n'
        f"REELS:\n{reels_text}"
    )
    text = _converse(client, config.CLASSIFY_MODEL, prompt, max_tokens=config.CLASSIFY_MAX_TOKENS)
    return _extract_json(text)


def _classify_indices(client, df, indices, category_names, allowed, tally, label):
    """Classify the given manifest indices in batches, writing results into df.

    Shared by the initial classify pass and each refinement re-classify pass.
    Mutates df and tally in place; checkpoints after every batch.
    """
    n_batches = (len(indices) + config.CLASSIFY_BATCH_SIZE - 1) // config.CLASSIFY_BATCH_SIZE
    print(
        f"{label}: {len(indices)} reel(s) in {n_batches} batch(es) of "
        f"{config.CLASSIFY_BATCH_SIZE} via {config.CLASSIFY_MODEL}..."
    )
    prog = Progress(n_batches, unit="batch")
    for start in range(0, len(indices), config.CLASSIFY_BATCH_SIZE):
        idx_batch = indices[start : start + config.CLASSIFY_BATCH_SIZE]
        batch_rows = [(idx, df.loc[idx]) for idx in idx_batch]
        prog.start(f"reels {start + 1}-{start + len(idx_batch)} of {len(indices)}...")
        try:
            results = _classify_batch(client, batch_rows, category_names)
        except Exception as exc:  # noqa: BLE001 — skip a bad batch, keep going
            prog.fail(str(exc))
            continue

        by_index = {r.get("index"): r for r in results}
        for local_i, idx in enumerate(idx_batch):
            if local_i not in by_index:
                # Model dropped this reel from its response — a processing gap,
                # not a decision. Leave the cell blank so the next run retries it
                # (is_empty() drives `pending`), rather than marking it done.
                continue
            r = by_index[local_i]
            category = r.get("category", config.UNCATEGORIZED_LABEL)
            if category not in allowed:
                category = config.UNCATEGORIZED_LABEL
            # On a re-classify pass a reel may move OUT of Uncategorized; keep the
            # tally accurate by decrementing its previous bucket first.
            prev = df.at[idx, "category"]
            if not manifest.is_empty(prev) and tally.get(prev):
                tally[prev] -= 1
            df.at[idx, "category"] = category
            df.at[idx, "confidence"] = str(r.get("confidence", ""))
            tally[category] += 1
        manifest.save(df)  # checkpoint after every batch
        prog.done()
    prog.summary()


def _refine_taxonomy(client, df, taxonomy, uncategorized_idx) -> list[dict]:
    """Ask the strong model for ADDITIONAL categories to cover uncategorized reels.

    Returns the new categories (possibly empty). Sends a sample of the currently
    uncategorized reels plus the existing category names, and instructs the model
    to propose only broadly-useful new buckets — not one-off labels.
    """
    sample_idx = uncategorized_idx
    if len(sample_idx) > config.TAXONOMY_SAMPLE_SIZE:
        step = len(sample_idx) / config.TAXONOMY_SAMPLE_SIZE
        sample_idx = [sample_idx[int(i * step)] for i in range(config.TAXONOMY_SAMPLE_SIZE)]

    digests = [f"{i + 1}. {_reel_digest(df.loc[idx])}" for i, idx in enumerate(sample_idx)]
    corpus = "\n\n".join(digests)
    existing = "\n".join(f"- {c['name']}: {c['description']}" for c in taxonomy)

    prompt = (
        "You are refining the taxonomy for a personal library of saved Instagram "
        "reels. The reels below could NOT be placed into any existing category.\n\n"
        f"EXISTING CATEGORIES:\n{existing}\n\n"
        f"Propose up to {config.TAXONOMY_REFINE_MAX_NEW} ADDITIONAL categories that "
        "would cover these reels. Rules:\n"
        "- New categories must be DISTINCT from the existing ones (no overlaps/renames).\n"
        "- Each must be broadly useful (cover several of these reels), not a one-off label.\n"
        "- If these reels are genuinely miscellaneous and warrant no new category, "
        "return an empty array.\n\n"
        "Respond with ONLY a JSON array of objects like "
        '{"name": "...", "description": "..."} — no prose.\n\n'
        f"UNCATEGORIZED REELS:\n{corpus}"
    )
    text = _converse(client, config.TAXONOMY_MODEL, prompt, max_tokens=config.TAXONOMY_MAX_TOKENS)
    new_cats = _extract_json(text)
    # Guard against the model re-proposing an existing name.
    existing_names = {c["name"] for c in taxonomy}
    new_cats = [c for c in new_cats if c.get("name") and c["name"] not in existing_names]
    return new_cats[: config.TAXONOMY_REFINE_MAX_NEW]


def run(limit: int | None = None, force: bool = False) -> None:
    """Discover a taxonomy (if needed) and classify reels.

    Args:
        limit: classify at most this many pending reels (None = all pending).
        force: rediscover taxonomy AND re-classify already-categorized reels.
    """
    df = manifest.load()
    if df.empty:
        print("Manifest is empty — run fetch/transcribe first.")
        return

    client = _client()

    # Soft-deleted reels are excluded from everything below: they shouldn't shape
    # the taxonomy, and classifying reels you've thrown away just burns tokens.
    # We keep the full frame (so df.at/manifest.save stay correct) and filter the
    # *index lists* instead.
    active_idx = set(manifest.active(df).index)
    taxonomy = _load_or_discover_taxonomy(client, df.loc[sorted(active_idx)], force)
    category_names = [c["name"] for c in taxonomy]
    allowed = set(category_names) | {config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL}

    # Reels needing classification. `reviewed_at` marks a category a human chose
    # in the review app — that always outranks the classifier, so even --force
    # leaves it alone. Without this guard the `categorize --force` you're told to
    # run after a big fetch would silently wipe every correction from your phone.
    pending = [
        idx for idx, row in df.iterrows()
        if idx in active_idx
        and manifest.is_empty(row["reviewed_at"])
        and (force or manifest.is_empty(row["category"]))
    ]
    if limit is not None:
        pending = pending[:limit]
    if not pending:
        print("Nothing to classify — all reels already categorized.")
        return

    tally: Counter[str] = Counter()
    _classify_indices(client, df, pending, category_names, allowed, tally, "Classifying")

    # --- Two-pass refinement: grow the taxonomy to cover uncategorized reels.
    # Only sweep UNCATEGORIZED reels (understood but unmatched); INSUFFICIENT
    # reels genuinely lack signal, so new categories won't help them.
    if config.TAXONOMY_REFINE and limit is None:
        for round_num in range(1, config.TAXONOMY_REFINE_MAX_ROUNDS + 1):
            # Consider ALL currently-uncategorized reels, not just those in this
            # run's `pending` — so a resumed run (or one interrupted mid-refine)
            # still sweeps reels left as Uncategorized by an earlier run.
            uncat = [
                idx for idx, row in df.iterrows()
                if row["category"] == config.UNCATEGORIZED_LABEL
                and idx in active_idx
                and manifest.is_empty(row["reviewed_at"])
            ]
            if len(uncat) < config.TAXONOMY_REFINE_MIN:
                break
            print(
                f"\nRefinement round {round_num}: {len(uncat)} reel(s) uncategorized "
                f"(>= {config.TAXONOMY_REFINE_MIN} threshold) — asking for new categories..."
            )
            new_cats = _refine_taxonomy(client, df, taxonomy, uncat)
            if not new_cats:
                print("  Model proposed no new categories; these reels are genuinely miscellaneous.")
                break

            taxonomy.extend(new_cats)
            category_names = [c["name"] for c in taxonomy]
            allowed |= {c["name"] for c in new_cats}
            config.CATEGORIES_PATH.write_text(json.dumps(taxonomy, indent=2))
            print(f"  Added {len(new_cats)} categor(y/ies) -> {config.CATEGORIES_PATH}")
            for c in new_cats:
                print(f"    - {c['name']}: {c['description']}")

            # Reclassify only the uncategorized reels against the expanded taxonomy.
            _classify_indices(client, df, uncat, category_names, allowed, tally, "Reclassifying")

    if tally:
        total = sum(tally.values())
        uncat_n = tally.get(config.UNCATEGORIZED_LABEL, 0)
        insuf_n = tally.get(config.INSUFFICIENT_LABEL, 0)
        print("\nCategory tally:")
        for name, count in tally.most_common():
            print(f"  {count:>4}  {name}")
        print(
            f"\nUnmatched: {uncat_n} uncategorized ({100 * uncat_n / total:.0f}%), "
            f"{insuf_n} insufficient-context ({100 * insuf_n / total:.0f}%)."
        )
    print(f"Categories written to {config.CSV_PATH}.")


if __name__ == "__main__":
    run()
