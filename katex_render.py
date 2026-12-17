"""Render text containing $...$ / $$...$$ LaTeX to a PNG with KaTeX in headless Chrome/Edge.

The Kindle PDF viewer cannot typeset maths, so notes that contain math are rasterised here and embedded
as images by pdf_review_builder. Returns None when no browser or KaTeX bundle is available, so callers
can fall back to plain text.
"""
import hashlib
import html
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    from PIL import Image, ImageChops
except ImportError:  # pragma: no cover
    Image = None

ROOT = Path(__file__).parent
KATEX_DIST = ROOT / "katex_render" / "node_modules" / "katex" / "dist"
CACHE = ROOT / "cache" / "math"
SCALE = 2  # device scale factor: sharper glyphs on the 300 ppi Scribe
BROWSERS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="{css}">
<script src="{js}"></script><script src="{auto}"></script>
<style>
html,body{{margin:0;background:#fff;color:#000}}
body{{width:{width}px;padding:6px 0;font:{size}px/1.4 Arial,Helvetica,sans-serif;font-weight:{weight}}}
.katex{{font-size:1.08em}}
</style></head><body><div id="t">{body}</div>
<script>renderMathInElement(document.getElementById("t"),
{{delimiters:[{{left:"$$",right:"$$",display:true}},{{left:"$",right:"$",display:false}}],throwOnError:false}});
</script></body></html>"""


BATCH_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="{css}">
<script src="{js}"></script><script src="{auto}"></script>
<style>
html,body{{margin:0;background:#fff;color:#000}}
.sep{{width:100%;height:4px;background:#0000ff}}
.blk{{padding:6px 0}}
.katex{{font-size:1.08em}}
</style></head><body>{blocks}<div class="sep"></div>
<script>renderMathInElement(document.body,
{{delimiters:[{{left:"$$",right:"$$",display:true}},{{left:"$",right:"$",display:false}}],throwOnError:false}});
</script></body></html>"""


def _browser():
    return next((b for b in BROWSERS if os.path.exists(b)), None)


def available():
    return Image is not None and _browser() is not None and (KATEX_DIST / "katex.min.js").exists()


def has_math(value):
    return "$" in str(value)


def _cache_path(text, width, size, bold):
    key = hashlib.sha1(f"{text}|{width}|{size}|{bold}".encode("utf-8")).hexdigest()[:20]
    return CACHE / f"{key}.png"


def _run_headless(html_text, width, height, timeout=40):
    with tempfile.TemporaryDirectory(prefix="katex-") as tmp:
        page = Path(tmp, "note.html")
        page.write_text(html_text, encoding="utf-8")
        shot = Path(tmp, "shot.png")
        cmd = [_browser(), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               f"--user-data-dir={Path(tmp, 'profile')}", "--allow-file-access-from-files",
               f"--force-device-scale-factor={SCALE}", f"--window-size={width},{height}",
               "--virtual-time-budget=4000", f"--screenshot={shot}", page.as_uri()]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kill only the browser we started (never by image name: that would hit the user's own).
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            return None
        if not shot.exists():
            return None
        with Image.open(shot) as im:
            return im.convert("RGB")


def _find_separator_bands(rgb_im):
    """Locate contiguous vertical bands of pure-blue (#0000ff) separator rows."""
    w, h = rgb_im.size
    sample_x = min(16, w - 1)
    # Sample a narrow vertical column at sample_x for speed.
    col = list(rgb_im.crop((sample_x, 0, sample_x + 1, h)).getdata())
    bands = []
    start = None
    for y, (r, g, b) in enumerate(col):
        is_sep = r < 40 and g < 40 and b > 215
        if is_sep and start is None:
            start = y
        elif not is_sep and start is not None:
            bands.append((start, y))
            start = None
    if start is not None:
        bands.append((start, h))
    return bands


def _save_trimmed(gray, out):
    box = ImageChops.invert(gray).getbbox()
    if not box:
        return False
    pad = 6 * SCALE
    box = (0, max(0, box[1] - pad), gray.width, min(gray.height, box[3] + pad))
    gray.crop(box).save(out)
    return True


def render_many(items):
    """Batch-render uncached (text, width, size, bold) items in as few headless browser launches as possible."""
    if not available():
        return
    CACHE.mkdir(parents=True, exist_ok=True)
    pending = []
    seen = set()
    for text, width, size, bold in items:
        out = _cache_path(text, width, size, bold)
        if out.exists() or out in seen:
            continue
        seen.add(out)
        pending.append((str(text), int(width), int(size), bool(bold), out))
    if not pending:
        return

    # Pack into chunks with conservative height estimates so one browser launch handles typical reviews.
    chunks, cur, est = [], [], 0
    for item in pending:
        text, width, size, bold, _ = item
        chars_per_line = max(12, int(width / (size * 0.52)))
        est_lines = sum(max(1, (len(p) + chars_per_line - 1) // chars_per_line) for p in text.splitlines() or [""])
        item_h = max(160, int(est_lines * size * 1.9) + 90)
        if cur and (est + item_h > 4200 or len(cur) >= 16):
            chunks.append((cur, min(5200, max(2400, est + 600))))
            cur, est = [], 0
        cur.append(item)
        est += item_h
    if cur:
        chunks.append((cur, min(5200, max(2400, est + 600))))

    css = (KATEX_DIST / "katex.min.css").as_uri()
    js = (KATEX_DIST / "katex.min.js").as_uri()
    auto = (KATEX_DIST / "contrib" / "auto-render.min.js").as_uri()

    for chunk, vp_height in chunks:
        max_w = max(w for _, w, _, _, _ in chunk)
        parts = []
        for text, w, size, bold, _ in chunk:
            body = html.escape(text).replace("\n", "<br>")
            weight = 700 if bold else 400
            parts.append(
                f'<div class="sep"></div><div class="blk" style="width:{w}px;'
                f'font:{size}px/1.4 Arial,Helvetica,sans-serif;font-weight:{weight}">{body}</div>'
            )
        doc = BATCH_PAGE.format(css=css, js=js, auto=auto, blocks="".join(parts))
        rgb = _run_headless(doc, max_w, vp_height)
        if rgb is None:
            continue
        bands = _find_separator_bands(rgb)
        if len(bands) != len(chunk) + 1:
            continue  # Fall back lazily to individual render() if layout exceeded viewport.
        for idx, (_, w, _, _, out) in enumerate(chunk):
            top = bands[idx][1] + 1
            bottom = bands[idx + 1][0] - 1
            if bottom <= top:
                continue
            crop_w = min(rgb.width, round(w * SCALE))
            gray = rgb.crop((0, top, crop_w, bottom)).convert("L")
            _save_trimmed(gray, out)


def render(text, width=1660, size=47, bold=False):
    """Return (png_path, css_width, css_height) or None. Output is SCALE x the CSS size."""
    if not available():
        return None
    CACHE.mkdir(parents=True, exist_ok=True)
    out = _cache_path(text, width, size, bold)
    if not out.exists():
        body = html.escape(str(text)).replace("\n", "<br>")
        doc = PAGE.format(
            css=(KATEX_DIST / "katex.min.css").as_uri(), js=(KATEX_DIST / "katex.min.js").as_uri(),
            auto=(KATEX_DIST / "contrib" / "auto-render.min.js").as_uri(),
            width=width, size=size, weight=700 if bold else 400, body=body)
        rgb = _run_headless(doc, width, 2600)
        if rgb is None or not _save_trimmed(rgb.convert("L"), out):
            return None
    with Image.open(out) as im:
        return str(out), im.width / SCALE, im.height / SCALE
