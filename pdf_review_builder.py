"""Offline PDF 1.4 writer. Geometry is expressed in 1860 x 2480 top-left units."""
from pathlib import Path
import re
import struct
import zlib

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import katex_render
except ImportError:
    katex_render = None


def _bitmap(path):
    """Return PDF image dictionary entries and the compressed bitmap."""
    if Image:
        with Image.open(path, formats=["PNG"]) as im:
            if im.width * im.height > 32_000_000:
                raise ValueError("Oversized page")
            rgba = im.convert("RGBA")
            gray = Image.new("L", im.size, 255)
            gray.paste(rgba.convert("L"), mask=rgba.getchannel("A"))
            return (f"/Width {im.width} /Height {im.height} /ColorSpace /DeviceGray /BitsPerComponent 8",
                    zlib.compress(gray.tobytes()))

    data = Path(path).read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected PNG")
    pos, chunks, palette = 8, [], b""
    while pos < len(data):
        size, tag = struct.unpack_from(">I4s", data, pos)
        block = data[pos+8:pos+8+size]
        pos += size + 12
        if tag == b"IDAT":
            chunks.append(block)
        elif tag == b"PLTE":
            palette = block
        elif tag == b"IEND":
            break
    w, h, bits, mode, comp, filt, interlace = struct.unpack_from(">IIBBBBB", data, 16)
    if (not w or not h or w*h > 32_000_000 or comp or filt or interlace
            or bits not in (1, 2, 4, 8) or mode not in (0, 2, 3, 4, 6)
            or (mode in (2, 4, 6) and bits != 8)):
        raise ValueError("Unsupported PNG format without Pillow")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[mode]
    color = "/DeviceRGB" if mode in (2, 6) else "/DeviceGray"
    if mode == 3:
        if not palette or len(palette) % 3:
            raise ValueError("Missing PNG palette")
        color = f"[/Indexed /DeviceRGB {len(palette)//3-1} <{palette.hex()}>]"
    packed = b"".join(chunks)
    stride = (w * channels * bits + 7) // 8
    decoder = zlib.decompressobj()
    raw = decoder.decompress(packed, (stride+1)*h+1)
    if not decoder.eof or len(raw) != (stride+1)*h:
        raise ValueError("Incomplete PNG")
    params = f"/Width {w} /Height {h} /ColorSpace {color} /BitsPerComponent {bits}"
    if mode in (0, 2, 3):
        # PDF's PNG predictor consumes the original filtered scanlines directly.
        return params + f" /DecodeParms << /Predictor 15 /Columns {w} /Colors {channels} /BitsPerComponent {bits} >>", packed
    prior = bytearray(stride)
    flat = bytearray()
    for start in range(0, len(raw), stride+1):
        op = raw[start]
        row = bytearray(raw[start+1:start+1+stride])
        if op > 4:
            raise ValueError("Unknown PNG filter")
        for i in range(stride):
            a = row[i-channels] if i >= channels else 0
            b = prior[i]
            c = prior[i-channels] if i >= channels else 0
            if op == 4:
                pred = min((a, b, c), key=lambda n: abs(a+b-c-n))
            else:
                pred = (0, a, b, (a+b)//2)[op]
            row[i] = (row[i]+pred) & 255
        for i in range(0, stride, channels):
            alpha = row[i+channels-1]
            flat.extend(255 - (255-v)*alpha//255 for v in row[i:i+channels-1])
        prior = row
    return params, zlib.compress(flat)


def _ink_overlay(path):
    """Transparent ink layer: all-black image whose soft mask is the stroke coverage of a black-on-white PNG."""
    if not Image:
        raise ValueError("Ink overlay needs Pillow")
    from PIL import ImageOps
    with Image.open(path, formats=["PNG"]) as im:
        if im.width * im.height > 32_000_000:
            raise ValueError("Oversized ink page")
        alpha = ImageOps.invert(im.convert("L"))
        return im.width, im.height, zlib.compress(bytes(im.width * im.height)), zlib.compress(alpha.tobytes())


def _stream(data, attrs=""):
    return f"<< {attrs} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"


class PDF:
    def __init__(self):
        self.objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
        self.pages = []
        for font in ("Helvetica", "Helvetica-Bold"):
            self.add(f"<< /Type /Font /Subtype /Type1 /BaseFont /{font} /Encoding /WinAnsiEncoding >>".encode())

    def add(self, data):
        self.objects.append(data)
        return len(self.objects)

    def finish(self):
        kids = " ".join(f"{n} 0 R" for n in self.pages)
        self.objects[1] = f"<< /Type /Pages /Count {len(self.pages)} /Kids [{kids}] >>".encode()
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, obj in enumerate(self.objects, 1):
            offsets.append(len(out))
            out.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
        start, size = len(out), len(offsets)+1
        out.extend(f"xref\n0 {size}\n0000000000 65535 f \n".encode())
        for n in offsets:
            out.extend(f"{n:010d} 00000 n \n".encode())
        out.extend(f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
        return bytes(out)

    def page(self, commands, image=None, extra=None):
        content = self.add(_stream((".24 0 0 -.24 0 595.2 cm\n" + "\n".join(commands)).encode("cp1252")))
        resources = "/Font << /F 3 0 R /B 4 0 R >>"
        xobjects = ({"Ink": image} if image else {}) | (extra or {})
        if xobjects:
            resources += " /XObject << " + " ".join(f"/{k} {v} 0 R" for k, v in xobjects.items()) + " >>"
        self.pages.append(self.add((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 446.4 595.2] "
                                   f"/Resources << {resources} >> /Contents {content} 0 R >>").encode()))


MATH = str.maketrans({"−": "-", "→": " -> ", "⇒": " => ", "≤": "<=", "≥": ">=", "≠": "!=",
                      "π": "pi", "θ": "theta", "√": "sqrt ", "∞": "infinity", "≈": "~", "∈": " in ",
                      "∫": "integral ", "Σ": "Sum ", "α": "alpha", "β": "beta", "∠": "angle "})


def _plain(value):
    return str(value).translate(MATH).encode("cp1252", "backslashreplace").decode("cp1252")


def text(x, y, value, size=48, bold=False, shade=".10"):
    escaped = _plain(value).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT {shade} g /{'B' if bold else 'F'} {size} Tf 1 0 0 -1 {x} {y} Tm ({escaped}) Tj ET"


def _char_width(ch, size):
    if ch in "WM@%&":
        return size * 0.96
    if ch.isupper():
        return size * 0.74
    if ch in "ilIjft.,:;!'|()[] ":
        return size * 0.34
    return size * 0.56


def _text_width(s, size):
    return sum(_char_width(ch, size) for ch in s)


def lines(value, size=48, max_width=1640):
    for part in _plain(value).splitlines():
        if not part.strip():
            yield ""
            continue
        row, width, pending_space = "", 0.0, ""
        for tok in re.findall(r"\S+|\s+", part):
            if tok.isspace():
                if row:
                    pending_space = tok
                continue
            w = _text_width(tok, size)
            sw = _text_width(pending_space, size) if row else 0.0
            if row and width + sw + w <= max_width:
                row += pending_space + tok
                width += sw + w
                pending_space = ""
            elif not row and w <= max_width:
                row, width, pending_space = tok, w, ""
            elif w <= max_width:
                yield row
                row, width, pending_space = tok, w, ""
            else:
                # Only split mid-token when a single unbroken token exceeds max_width.
                if row:
                    yield row
                    row, width, pending_space = "", 0.0, ""
                for ch in tok:
                    cw = _char_width(ch, size)
                    if row and width + cw > max_width:
                        yield row
                        row, width = "", 0.0
                    row += ch
                    width += cw
        if row:
            yield row


def _format_question(value):
    if not value:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


class Review:
    def __init__(self, title, overlays=None):
        self.overlays = dict(overlays or {})
        self.title = _plain(title).replace("\n", " ")[:34]
        self.pdf = PDF()
        self.ops = []
        self.extra = {}

    def flush(self):
        if self.ops:
            number = len(self.pdf.pages) + 1
            self.ops.append(text(1680, 2410, str(number).zfill(2), 37, True))
            if number in self.overlays:  # the student's own ink, drawn last so it sits on top of the page
                w, h, black, alpha = _ink_overlay(self.overlays[number])
                head = f"/Type /XObject /Subtype /Image /Filter /FlateDecode /Width {w} /Height {h} /ColorSpace /DeviceGray /BitsPerComponent 8"
                mask = self.pdf.add(_stream(alpha, head))
                self.extra["Ov"] = self.pdf.add(_stream(black, head + f" /SMask {mask} 0 R"))
                self.ops.append("q 1860 0 0 -2480 0 2480 cm /Ov Do Q")
            self.pdf.page(self.ops, self.image, self.extra)
            self.ops, self.extra = [], {}

    def start(self, section):
        self.flush()
        self.section, self.image, self.y = section, None, 200
        self.ops = [text(92, 115, section, 54, True), text(92, 2410, self.title, 36),
                    ".15 G 5 w 92 162 m 1768 162 l S", ".5 G 3 w 92 2340 m 1768 2340 l S"]

    def room(self, height):
        if self.y + height > 2300:
            self.start(self.section)

    def section_break(self, min_room=240):
        """Separate numbered review items with clear vertical breathing room and a subtle rule."""
        if self.y <= 210:
            return
        self.room(min_room)
        if self.y > 210:
            self.y += 14
            self.ops.append(f"q .80 G 2 w 100 {self.y} m 1760 {self.y} l S Q")
            self.y += 32

    def math_block(self, value, bold):
        """Typeset $...$ maths with KaTeX and embed it as an image. Returns False to fall back to text."""
        size = 52 if bold else 47
        try:
            rendered = katex_render.render(value, 1640, size, bold)
        except Exception:
            rendered = None
        if not rendered:
            return False
        path, w, h = rendered
        attrs, data = _bitmap(path)
        name = f"M{len(self.extra)}"
        gap = 20 if bold else 28
        self.room(h + (120 if bold else gap))
        self.extra[name] = self.pdf.add(_stream(data, "/Type /XObject /Subtype /Image /Filter /FlateDecode " + attrs))
        self.ops.append(f"q {w:.1f} 0 0 -{h:.1f} 100 {self.y + h:.1f} cm /{name} Do Q")
        self.y = round(self.y + h + gap)
        return True

    def paragraph(self, value, bold=False):
        if katex_render and "$" in str(value) and self.math_block(value, bold):
            return
        size = 52 if bold else 47
        ascent = round(size * 0.85)
        line_h = 68 if bold else 64
        gap = 20 if bold else 28
        wrapped = list(lines(value, size))
        if bold:
            self.room(len(wrapped) * line_h + 120)
        for line in wrapped:
            self.room(line_h)
            self.ops.append(text(100, self.y + ascent, line, size, bold))
            self.y += line_h
        self.y += gap

    def blank(self, page):
        """Header-only page left empty on purpose for the student's own corrections."""
        self.start(f"Your corrections   /   Page {page}")

    def question_box(self, value):
        """Render the full original question in a clean callout above the student's work."""
        q = _format_question(value)
        if not q:
            return False
        y0 = 186
        rendered = None
        if katex_render and "$" in q:
            try:
                rendered = katex_render.render(q, 1600, 40, False)
            except Exception:
                rendered = None
        if rendered:
            path, w, h = rendered
            attrs, data = _bitmap(path)
            name = f"Q{len(self.extra)}"
            box_h = round(56 + h + 18)
            self.extra[name] = self.pdf.add(_stream(data, "/Type /XObject /Subtype /Image /Filter /FlateDecode " + attrs))
            self.ops += [
                f"q .68 G 2.5 w 100 {y0} 1660 {box_h} re S Q",
                f"q .20 g 100 {y0} 10 {box_h} re f Q",
                text(130, y0 + 36, "QUESTION", 28, True, ".35"),
                f"q {w:.1f} 0 0 -{h:.1f} 130 {y0 + 52 + h:.1f} cm /{name} Do Q",
            ]
        else:
            wrapped = list(lines(q, 40, max_width=1600))
            box_h = 56 + len(wrapped) * 54 + 14
            self.ops += [
                f"q .68 G 2.5 w 100 {y0} 1660 {box_h} re S Q",
                f"q .20 g 100 {y0} 10 {box_h} re f Q",
                text(130, y0 + 36, "QUESTION", 28, True, ".35"),
            ]
            ty = y0 + 92
            for line in wrapped:
                self.ops.append(text(130, ty, line, 40, False, ".10"))
                ty += 54
        self.y = y0 + box_h + 20
        return True

    def source(self, entry):
        self.start(f"Marked work   /   Page {entry['page']}")
        has_question = self.question_box(entry.get("question"))
        attrs, data = _bitmap(entry["png_path"])
        self.image = self.pdf.add(_stream(data, "/Type /XObject /Subtype /Image /Filter /FlateDecode " + attrs))
        marks = entry.get("annotations", [])
        top = self.y if has_question else 190
        max_w = 1290 if marks else 1560
        if has_question:
            avail_h = (1910 - top) if marks else (2290 - top)
            if marks and avail_h < 1200:
                avail_h = 2280 - top
            width = min(max_w, max(900, (avail_h * 3) // 4))
        else:
            width = max_w
        height, left = width*4//3, (1860-width)//2
        self.ops.append(f"q {width} 0 0 -{height} {left} {top+height} cm /Ink Do Q")
        notes = []
        placed = []
        for i, mark in enumerate(marks, 1):
            x, y, w, h = (float(mark[k+"_pct"]) for k in "xywh")
            if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1
                    and x+w <= 1.000001 and y+h <= 1.000001):
                raise ValueError("Annotation outside page")
            rx, ry, rw, rh = round(left+x*width), round(top+y*height), round(w*width), round(h*height)
            # Pad the dashed frame outward so it does not cover the student's strokes.
            pad = 18
            px = max(left - pad, rx - pad)
            py = max(top - pad, ry - pad)
            px2 = min(left + width + pad, rx + rw + pad)
            py2 = min(top + height + pad, ry + rh + pad)
            pw, ph = px2 - px, py2 - py
            placed.append(dict(i=i, px=px, py=py, pw=pw, ph=ph, on_left=(px + pw / 2) < 930, mark=mark))

        badge_w, badge_h, gap = 92, 58, 12
        for side in (True, False):
            side_items = sorted((p for p in placed if p["on_left"] == side), key=lambda p: p["py"])
            min_y = top
            for p in side_items:
                by = max(min_y, min(top + height - badge_h, p["py"]))
                p["by"] = by
                min_y = by + badge_h + gap
            max_bottom = top + height - badge_h
            if side_items and side_items[-1]["by"] > max_bottom:
                side_items[-1]["by"] = max_bottom
                for idx in range(len(side_items) - 2, -1, -1):
                    limit = side_items[idx + 1]["by"] - badge_h - gap
                    if side_items[idx]["by"] > limit:
                        side_items[idx]["by"] = max(top, limit)

        for p in placed:
            i, px, py, pw, ph, by = p["i"], p["px"], p["py"], p["pw"], p["ph"], p["by"]
            badge = f"[{i}]"
            bx = max(24, left - badge_w - 42) if p["on_left"] else min(1860 - badge_w - 24, left + width + 42)
            self.ops.append(f"q .52 .06 .08 RG 5 w [22 14] 0 d {px} {py} {pw} {ph} re S Q")
            ly = by + badge_h // 2
            ty = min(max(ly, py + 6), py + ph - 6)
            lx1 = bx + badge_w if p["on_left"] else bx
            lx2 = px if p["on_left"] else px + pw
            if abs(lx2 - lx1) > 4:
                self.ops.append(f"q .55 G 2.5 w [8 10] 0 d {lx1} {ly} m {lx2} {ty} l S Q")
            tx = bx + (9 if i < 10 else 2)
            self.ops += [f"q .12 g {bx} {by} {badge_w} {badge_h} re f Q",
                         text(tx, by + 44, badge, 40, True, "1")]
            mark = p["mark"]
            notes.append(f"{badge} {mark.get('severity', 'Review')} / {mark.get('label', '')}  {mark.get('comment', '')}")

        div_y = top + height + 24
        self.y = div_y + 28
        if notes:
            if div_y <= 2170:
                self.ops.append(f".15 G 4 w 92 {div_y} m 1768 {div_y} l S")
                self.section = f"Notes   /   Page {entry['page']}"
            else:
                self.start(f"Notes   /   Page {entry['page']}")
            for note in notes:
                self.paragraph(note)


def _prewarm_math(pages, summary, corrections, practice_problems):
    """Batch-render all KaTeX paragraphs in one browser pass before laying out the PDF."""
    if not (katex_render and hasattr(katex_render, "render_many")):
        return
    jobs = []
    def add(value, bold=False, width=1640, size=None):
        if value and "$" in str(value):
            jobs.append((str(value), width, size or (52 if bold else 47), bold))
    for entry in pages:
        q = _format_question(entry.get("question"))
        if q:
            add(q, bold=False, width=1600, size=40)
        for i, mark in enumerate(entry.get("annotations", []), 1):
            add(f"[{i}] {mark.get('severity', 'Review')} / {mark.get('label', '')}  {mark.get('comment', '')}")
    if summary:
        add(summary)
    for i, item in enumerate(corrections, 1):
        add(f"{i:02}   {item.get('problem', 'Correction')}", True)
        q = _format_question(item.get("question"))
        if q:
            add(f"Question   {q}")
        for key, label in (("mistake", "Issue"), ("fix", "Correction")):
            if item.get(key):
                add(f"{label}   {item[key]}")
        steps = item.get("step_by_step", [])
        for n, step in enumerate([steps] if isinstance(steps, str) else steps, 1):
            add(f"Step {n}   {step}")
    for problem in practice_problems:
        add(problem["prompt"], True)
        if problem.get("hint"):
            add("Hint   " + problem["hint"])
    if jobs:
        try:
            katex_render.render_many(jobs)
        except Exception:
            pass


def build_review_pdf(notebook_id, title, pages, summary="", corrections=(), practice_problems=(), ink_overlays=None):
    """Return (PDF bytes, physical page count) for ordered cached PNG entries."""
    if not pages:
        raise ValueError("Provide a source page")
    _prewarm_math(pages, summary, corrections, practice_problems)
    review = Review(title or notebook_id, ink_overlays)
    for entry in pages:
        review.source(entry)
        # Empty page for the student's corrections, only when the page has an actual issue/hint (not just "ok").
        flagged = any(str(m.get("severity", "")).lower() != "ok" for m in entry.get("annotations", []))
        if flagged and entry.get("space_after", True):
            review.blank(entry["page"])
    if summary or corrections:
        review.start("Review & worked solutions")
        if summary:
            review.paragraph("Summary", True)
            review.paragraph(summary)
        for i, item in enumerate(corrections, 1):
            review.section_break(240)
            review.paragraph(f"{i:02}   {item.get('problem', 'Correction')}", True)
            q = _format_question(item.get("question"))
            if q:
                review.paragraph(f"Question   {q}")
            for key, label in (("mistake", "Issue"), ("fix", "Correction")):
                if item.get(key):
                    review.paragraph(f"{label}   {item[key]}")
            steps = item.get("step_by_step", [])
            for n, step in enumerate([steps] if isinstance(steps, str) else steps, 1):
                review.paragraph(f"Step {n}   {step}")
    for i, problem in enumerate(practice_problems, 1):
        review.start(f"Practice   /   {i:02}")
        review.paragraph(problem["prompt"], True)
        if problem.get("hint"):
            review.paragraph("Hint   " + problem["hint"])
        remaining = int(problem.get("workspace_lines", 12))
        if not 1 <= remaining <= 100:
            raise ValueError("Use 1 to 100 workspace lines")
        while remaining:
            review.room(130)
            n = int(min(remaining, (2300 - review.y) // 130))
            if n < 1:
                review.start(review.section)
                continue
            review.ops.append(f".50 G 3 w 100 {review.y} 1660 {n*130} re S")
            for j in range(1, n):
                y = review.y + j*130
                review.ops.append(f".65 G 3 w 100 {y} m 1760 {y} l S")
            remaining -= n
            review.y += 130*n
    review.flush()
    return review.pdf.finish(), len(review.pdf.pages)
