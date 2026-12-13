"""Stage 6 — Clickable HTML browser + Instagram-style player for your reels.

Renders the manifest as a single self-contained output/reels.html with two views:

  * Browse — reels grouped by category as cards, with a live text filter.
  * Player — a full-screen, vertical scroll-snap feed scoped to one category:
    videos autoplay as they scroll into view (like Instagram), with the
    caption / transcript / creator shown in a side panel on the right.

Everything is local: the player streams the downloaded data/videos/*.mp4 files,
no API calls, nothing sent anywhere. This is the safe alternative to
reorganizing saves inside Instagram — an organized, watchable view of your
library without touching your account.
"""
from __future__ import annotations

import html
import json
from collections import Counter

import config
import manifest
from transcribe import NO_SPEECH

# Videos live in data/videos/ and the HTML in output/, so link relatively.
_VIDEO_REL = "../data/videos"

# Cap embedded text so the single HTML file stays a reasonable size.
_CAP_CAPTION = 800
_CAP_TRANSCRIPT = 600


def _clip(text, limit: int) -> str:
    if manifest.is_empty(text):
        return ""
    t = " ".join(str(text).split())
    return t if len(t) <= limit else t[:limit].rstrip() + "…"


def _caption_snippet(caption: str, limit: int = 220) -> str:
    return _clip(caption, limit)


def _reel_data(df) -> list[dict]:
    """Compact per-reel records for the embedded player (JS builds the feed)."""
    out = []
    for _, row in df.iterrows():
        has_video = not manifest.is_empty(row.get("video_path"))
        transcript = row.get("transcript", "")
        if not manifest.is_empty(transcript) and str(transcript).strip() == NO_SPEECH:
            transcript = ""
        category = row.get("category")
        out.append({
            "shortcode": str(row["shortcode"]),
            "url": str(row["url"]),
            "owner": str(row.get("owner_username", "")),
            "caption": _clip(row.get("caption", ""), _CAP_CAPTION),
            "transcript": _clip(transcript, _CAP_TRANSCRIPT),
            "category": None if manifest.is_empty(category) else str(category),
            "confidence": "" if manifest.is_empty(row.get("confidence")) else str(row["confidence"]),
            "video": f"{_VIDEO_REL}/{html.escape(str(row['shortcode']))}.mp4" if has_video else None,
        })
    return out


def _embed_json(data) -> str:
    """JSON safe to inline inside a <script> tag (no </script> breakout)."""
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _anchor(name: str) -> str:
    return name.lower().replace(" ", "-").replace("&", "and")


def _card(row) -> str:
    """One reel card for the browse view. All user text is HTML-escaped."""
    shortcode = html.escape(str(row["shortcode"]))
    url = html.escape(str(row["url"]))
    owner = html.escape(str(row.get("owner_username", "")))
    caption = html.escape(_caption_snippet(row.get("caption", "")))
    conf = "" if manifest.is_empty(row.get("confidence")) else str(row["confidence"])
    conf_badge = f'<span class="conf">{html.escape(conf)}</span>' if conf else ""

    video_link = ""
    if not manifest.is_empty(row.get("video_path")):
        video_link = f'<a class="vid" href="{_VIDEO_REL}/{shortcode}.mp4">▶ local video</a>'

    search = html.escape(f"{owner} {caption}".lower())
    return (
        f'<div class="card" data-text="{search}">'
        f'<div class="meta"><a class="owner" href="https://www.instagram.com/{owner}/" '
        f'target="_blank" rel="noopener">@{owner}</a>{conf_badge}</div>'
        f'<p class="cap">{caption or "<em>(no caption)</em>"}</p>'
        f'<div class="links"><a href="{url}" target="_blank" rel="noopener">Open reel ↗</a>{video_link}</div>'
        f"</div>"
    )


def _section(name: str, rows) -> str:
    anchor = html.escape(_anchor(name))
    title = html.escape(name)
    n_playable = sum(1 for _, r in rows.iterrows() if not manifest.is_empty(r.get("video_path")))
    play = (
        f'<button class="play" data-category="{html.escape(name)}">▶ Play {n_playable}</button>'
        if n_playable else ""
    )
    cards = "\n".join(_card(r) for _, r in rows.iterrows())
    return (
        f'<section id="{anchor}"><h2>{title} '
        f'<span class="count">{len(rows)}</span>{play}</h2>'
        f'<div class="grid">{cards}</div></section>'
    )


def build_html(df) -> str:
    total = len(df)
    counts = Counter(
        c if not manifest.is_empty(c) else "(unclassified)" for c in df["category"]
    )
    fallbacks = [config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL, "(unclassified)"]
    ordered = [n for n, _ in counts.most_common() if n not in fallbacks]
    ordered += [n for n in fallbacks if counts.get(n)]

    nav = "\n".join(
        f'<a href="#{html.escape(_anchor(n))}">{html.escape(n)} <b>{counts[n]}</b></a>'
        for n in ordered
    )

    sections = []
    for name in ordered:
        key = None if name == "(unclassified)" else name
        rows = df[df["category"].isna()] if key is None else df[df["category"] == key]
        sections.append(_section(name, rows))

    # Real categories only (exclude fallbacks) — the choices offered when a
    # human relabels an Insufficient Context / Uncategorized reel in the player.
    choices = [n for n in ordered if n not in (
        config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL, "(unclassified)"
    )]

    return _TEMPLATE.format(
        total=total,
        n_categories=len(ordered),
        nav=nav,
        sections="\n".join(sections),
        data=_embed_json(_reel_data(df)),
        choices=_embed_json(choices),
    )


def run(limit: int | None = None, force: bool = False) -> None:
    """CLI entrypoint for the `gallery` stage (limit/force accepted, unused)."""
    df = manifest.load()
    if df.empty:
        print("Manifest is empty — run the pipeline first.")
        return
    df = manifest.active(df)  # soft-deleted reels are hidden here too
    if df.empty:
        print("Every reel is soft-deleted — nothing to render.")
        return

    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config.GALLERY_PATH.write_text(build_html(df))
    print(f"Gallery written to {config.GALLERY_PATH}")
    print(f"Open it with: open {config.GALLERY_PATH}")


# --- Self-contained page template (no external CSS/JS) -------------------
_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Saved Reels — organized</title>
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font: 15px/1.5 -apple-system, system-ui, sans-serif;
         background: Canvas; color: CanvasText; }}
  header {{ position: sticky; top: 0; background: Canvas; padding: 16px 20px;
           border-bottom: 1px solid color-mix(in srgb, CanvasText 15%, transparent); z-index: 10; }}
  h1 {{ margin: 0 0 4px; font-size: 20px; }}
  .sub {{ opacity: .6; font-size: 13px; }}
  #q {{ width: 100%; margin-top: 12px; padding: 9px 12px; font-size: 14px;
        border: 1px solid color-mix(in srgb, CanvasText 25%, transparent);
        border-radius: 8px; background: Canvas; color: CanvasText; }}
  nav {{ display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 20px;
         border-bottom: 1px solid color-mix(in srgb, CanvasText 12%, transparent); }}
  nav a {{ font-size: 12px; text-decoration: none; padding: 4px 9px; border-radius: 999px;
           background: color-mix(in srgb, CanvasText 8%, transparent); color: CanvasText; }}
  nav a b {{ opacity: .5; font-weight: 600; }}
  main {{ padding: 8px 20px 60px; max-width: 1100px; margin: 0 auto; }}
  section {{ margin-top: 28px; scroll-margin-top: 130px; }}
  h2 {{ font-size: 16px; border-bottom: 2px solid color-mix(in srgb, CanvasText 20%, transparent);
        padding-bottom: 6px; display: flex; align-items: center; gap: 10px; }}
  h2 .count {{ font-size: 12px; opacity: .5; font-weight: 500; }}
  .play {{ margin-left: auto; font-size: 12px; padding: 4px 12px; border-radius: 999px;
           border: 1px solid color-mix(in srgb, CanvasText 30%, transparent);
           background: CanvasText; color: Canvas; cursor: pointer; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px; }}
  .card {{ border: 1px solid color-mix(in srgb, CanvasText 15%, transparent);
           border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 8px; }}
  .meta {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
  .owner {{ font-weight: 600; text-decoration: none; color: CanvasText; }}
  .conf {{ font-size: 11px; opacity: .55; }}
  .cap {{ margin: 0; font-size: 13px; opacity: .85; flex: 1; }}
  .links {{ display: flex; gap: 12px; font-size: 12px; }}
  .links a {{ text-decoration: none; }}
  .vid {{ opacity: .7; }}
  section.hidden, .card.hidden {{ display: none; }}

  /* --- Player overlay ------------------------------------------------ */
  #player {{ position: fixed; inset: 0; background: #000; z-index: 100; display: none; }}
  #player.open {{ display: block; }}
  #feed {{ height: 100%; overflow-y: scroll; scroll-snap-type: y mandatory; }}
  .slide {{ height: 100vh; scroll-snap-align: start; display: flex;
            align-items: center; justify-content: center; gap: 0; }}
  .stage {{ display: flex; height: 100%; width: 100%; max-width: 1100px; margin: 0 auto; }}
  .vwrap {{ flex: 1; display: flex; align-items: center; justify-content: center; min-width: 0; }}
  .slide video {{ height: 90vh; max-width: 100%; border-radius: 12px; background: #111; }}
  .side {{ width: 340px; flex-shrink: 0; padding: 40px 24px; color: #fff; overflow-y: auto;
           background: linear-gradient(180deg, transparent, rgba(0,0,0,.3)); }}
  .side .owner {{ color: #fff; font-size: 16px; }}
  .side h3 {{ font-size: 12px; text-transform: uppercase; letter-spacing: .05em;
              opacity: .5; margin: 20px 0 6px; }}
  .side .cat {{ display: inline-block; font-size: 12px; padding: 3px 10px; border-radius: 999px;
               background: rgba(255,255,255,.15); margin-top: 8px; }}
  .side p {{ font-size: 14px; opacity: .9; white-space: pre-wrap; }}
  .side .tx {{ font-size: 13px; opacity: .7; max-height: 30vh; overflow-y: auto; }}
  .side a.ext {{ color: #6cf; font-size: 13px; text-decoration: none; }}
  #close {{ position: fixed; top: 16px; right: 20px; z-index: 101; font-size: 22px;
            background: rgba(0,0,0,.5); color: #fff; border: none; border-radius: 999px;
            width: 40px; height: 40px; cursor: pointer; }}
  #ptitle {{ position: fixed; top: 18px; left: 20px; z-index: 101; color: #fff;
             font-size: 14px; opacity: .8; }}
  .side select.relabel {{ width: 100%; padding: 8px 10px; font-size: 14px; border-radius: 8px;
             background: rgba(255,255,255,.12); color: #fff;
             border: 1px solid rgba(255,255,255,.25); }}
  .side select.relabel option {{ color: CanvasText; background: Canvas; }}
  #labelbar {{ position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
             z-index: 200; display: none; gap: 10px; align-items: center;
             background: CanvasText; color: Canvas; padding: 8px 14px; border-radius: 999px;
             box-shadow: 0 4px 16px rgba(0,0,0,.3); font-size: 13px; }}
  #labelbar.show {{ display: flex; }}
  #labelbar button {{ font-size: 12px; padding: 4px 12px; border-radius: 999px; cursor: pointer;
             border: none; background: Canvas; color: CanvasText; }}
  #labelbar #clearlabels {{ background: transparent; color: Canvas; opacity: .7; }}
  @media (max-width: 720px) {{
    .stage {{ flex-direction: column; }}
    .side {{ width: 100%; padding: 12px 16px 24px; }}
    .slide video {{ height: 60vh; }}
  }}
</style>
</head>
<body>
<header>
  <h1>Saved Reels — organized</h1>
  <div class="sub">{total} reels · {n_categories} categories · generated locally, nothing sent anywhere</div>
  <input id="q" type="search" placeholder="Filter by creator or caption…" autocomplete="off">
</header>
<nav>{nav}</nav>
<main>{sections}</main>

<div id="player">
  <div id="ptitle"></div>
  <button id="close" title="Close (Esc)">✕</button>
  <div id="feed"></div>
</div>

<div id="labelbar">
  <span id="labelcount">0 manual labels</span>
  <button id="export">⬇ Export labels CSV</button>
  <button id="clearlabels" title="Clear all manual labels">clear</button>
</div>

<script id="reeldata" type="application/json">{data}</script>
<script id="choicedata" type="application/json">{choices}</script>
<script>
  const REELS = JSON.parse(document.getElementById('reeldata').textContent);
  const CHOICES = JSON.parse(document.getElementById('choicedata').textContent);
  const LABELS = JSON.parse(localStorage.getItem('reelLabels') || '{{}}');

  const labelBar = document.getElementById('labelbar');
  const labelCount = document.getElementById('labelcount');
  function updateLabelBar() {{
    const n = Object.keys(LABELS).length;
    labelCount.textContent = n + ' manual label' + (n === 1 ? '' : 's');
    labelBar.classList.toggle('show', n > 0);
  }}

  function csvCell(s) {{ return '"' + String(s).replace(/"/g, '""') + '"'; }}
  document.getElementById('export').addEventListener('click', () => {{
    const rows = [['shortcode', 'category']];
    for (const [sc, cat] of Object.entries(LABELS)) rows.push([sc, cat]);
    const csv = rows.map(r => r.map(csvCell).join(',')).join('\\n');
    const blob = new Blob([csv], {{ type: 'text/csv' }});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'reel_labels.csv';
    a.click();
    URL.revokeObjectURL(a.href);
  }});
  document.getElementById('clearlabels').addEventListener('click', () => {{
    if (!confirm('Clear all manual labels?')) return;
    for (const k of Object.keys(LABELS)) delete LABELS[k];
    localStorage.removeItem('reelLabels');
    updateLabelBar();
    document.querySelectorAll('.relabel').forEach(s => s.value = '');
  }});
  updateLabelBar();

  // --- Browse filter ---
  const q = document.getElementById('q');
  q.addEventListener('input', () => {{
    const term = q.value.trim().toLowerCase();
    document.querySelectorAll('main section').forEach(sec => {{
      let shown = 0;
      sec.querySelectorAll('.card').forEach(card => {{
        const hit = !term || card.dataset.text.includes(term);
        card.classList.toggle('hidden', !hit);
        if (hit) shown++;
      }});
      sec.classList.toggle('hidden', shown === 0);
    }});
  }});

  // --- Player ---
  const player = document.getElementById('player');
  const feed = document.getElementById('feed');
  const ptitle = document.getElementById('ptitle');
  const esc = s => s.replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
  let io = null;
  // Sound preference: browsers only autoplay muted, so slides start muted until
  // you unmute once (tap a video or press 'm'); after that every scrolled-to
  // slide inherits sound. Remembered across the session.
  let soundOn = false;
  function applySound() {{ feed.querySelectorAll('video').forEach(v => v.muted = !soundOn); }}

  function openPlayer(category) {{
    const items = REELS.filter(r => r.video && r.category === category);
    if (!items.length) return;
    ptitle.textContent = category + ' · ' + items.length + ' reels · ↑↓ navigate · tap or m for sound';
    feed.innerHTML = items.map(r => `
      <div class="slide">
        <div class="stage">
          <div class="vwrap">
            <video src="${{esc(r.video)}}" loop muted playsinline preload="none"></video>
          </div>
          <div class="side">
            <a class="owner ext" href="https://www.instagram.com/${{esc(r.owner)}}/" target="_blank" rel="noopener">@${{esc(r.owner)}}</a>
            <div><span class="cat">${{esc(r.category || '')}}</span></div>
            <h3>Caption</h3>
            <p>${{r.caption ? esc(r.caption) : '<em>(none)</em>'}}</p>
            ${{r.transcript ? '<h3>Transcript</h3><div class="tx">' + esc(r.transcript) + '</div>' : ''}}
            <h3>Assign category</h3>
            <select class="relabel" data-shortcode="${{esc(r.shortcode)}}">
              <option value="">— pick a category —</option>
              ${{CHOICES.map(c => `<option value="${{esc(c)}}" ${{LABELS[r.shortcode]===c?'selected':''}}>${{esc(c)}}</option>`).join('')}}
            </select>
            <h3>Link</h3>
            <a class="ext" href="${{esc(r.url)}}" target="_blank" rel="noopener">Open on Instagram ↗</a>
          </div>
        </div>
      </div>`).join('');

    feed.querySelectorAll('.relabel').forEach(sel =>
      sel.addEventListener('change', () => {{
        if (sel.value) LABELS[sel.dataset.shortcode] = sel.value;
        else delete LABELS[sel.dataset.shortcode];
        localStorage.setItem('reelLabels', JSON.stringify(LABELS));
        updateLabelBar();
      }}));

    player.classList.add('open');
    document.body.style.overflow = 'hidden';
    feed.scrollTop = 0;

    // Autoplay the video that's centered; pause + reset the rest.
    io = new IntersectionObserver(entries => {{
      entries.forEach(e => {{
        const v = e.target.querySelector('video');
        if (!v) return;
        if (e.isIntersecting && e.intersectionRatio > 0.6) {{
          v.muted = !soundOn;  // inherit the current sound preference
          v.play().catch(() => {{}});
        }} else {{
          v.pause();
        }}
      }});
    }}, {{ root: feed, threshold: [0, 0.6, 1] }});
    feed.querySelectorAll('.slide').forEach(s => io.observe(s));
    // Kick off the first video.
    const first = feed.querySelector('video');
    if (first) first.play().catch(() => {{}});
  }}

  function closePlayer() {{
    player.classList.remove('open');
    document.body.style.overflow = '';
    if (io) {{ io.disconnect(); io = null; }}
    feed.querySelectorAll('video').forEach(v => v.pause());
    feed.innerHTML = '';
  }}

  // Snap-scroll to the slide nearest the top, offset by `dir` (+1 next, -1 prev).
  function moveSlide(dir) {{
    const slides = [...feed.querySelectorAll('.slide')];
    if (!slides.length) return;
    const h = feed.clientHeight;
    const cur = Math.round(feed.scrollTop / h);
    const next = Math.min(slides.length - 1, Math.max(0, cur + dir));
    slides[next].scrollIntoView({{ behavior: 'smooth' }});
  }}

  document.querySelectorAll('.play').forEach(btn =>
    btn.addEventListener('click', () => openPlayer(btn.dataset.category)));
  document.getElementById('close').addEventListener('click', closePlayer);

  document.addEventListener('keydown', e => {{
    if (!player.classList.contains('open')) return;
    // Don't hijack keys while typing in the category dropdown.
    if (e.target.tagName === 'SELECT') return;
    switch (e.key) {{
      case 'Escape': closePlayer(); break;
      case 'ArrowDown': case 'ArrowRight': case 'j':
        e.preventDefault(); moveSlide(1); break;
      case 'ArrowUp': case 'ArrowLeft': case 'k':
        e.preventDefault(); moveSlide(-1); break;
      case ' ': {{  // Space: play/pause the centered video
        e.preventDefault();
        const h = feed.clientHeight;
        const v = feed.querySelectorAll('.slide')[Math.round(feed.scrollTop / h)]?.querySelector('video');
        if (v) v.paused ? v.play().catch(()=>{{}}) : v.pause();
        break;
      }}
      case 'm': case 'M':  // toggle sound for the whole feed
        soundOn = !soundOn; applySound(); break;
    }}
  }});

  // Tap a video to toggle play/pause; also turns sound ON for the session.
  feed.addEventListener('click', e => {{
    if (e.target.tagName === 'VIDEO') {{
      if (!soundOn) {{ soundOn = true; applySound(); }}
      e.target.paused ? e.target.play().catch(()=>{{}}) : e.target.pause();
    }}
  }});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    run()
