"""Local Scribe KDF/Ion ink conversion. See README for format references."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from amazon.ion import simpleion
from amazon.ion.symbols import SymbolTableCatalog, shared_symbol_table

CATALOG = SymbolTableCatalog()
CATALOG.register(shared_symbol_table("YJ_symbols", 10, [f"${i}" for i in range(10, 826)]))
MAX_BYTES = 128 * 1024 * 1024


def fragments(path):
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("NBK over 128 MiB")
    data = path.read_bytes()
    # Kindle inserts a KiB after byte 1024 and after each further MiB.
    offset = 1024
    parts = [data[:offset]]
    while data[offset:offset+5] == b"\xfaP\x0a_\x01":
        offset += 1024
        parts.append(data[offset:offset + 1048576])
        offset += 1048576
    parts.append(data[offset:])
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(b"".join(parts))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        rows = dict(db.execute("SELECT id,payload_value FROM fragments"))
        for key, value, deleted in db.execute("SELECT id,payload_value,deleted FROM local_delta_fragments"):
            if deleted:
                rows.pop(key, None)
            else:
                rows[key] = value
        return rows


def coordinates(blob, count):
    if (not 0 < count <= 1000000 or blob[:2] != b"\x01\x01"
            or int.from_bytes(blob[2:6], "little") != count):
        raise ValueError("Unsupported coordinate stream")
    cursor = 6 + (count + 1) // 2
    position = velocity = 0
    for i in range(count):
        code = (blob[6 + i // 2] >> (0 if i % 2 else 4)) & 15
        size = code & 3
        delta = size
        if not code & 4:
            delta = int.from_bytes(blob[cursor:cursor+size], "little")
            cursor += size
        if code & 8:
            delta = -delta
        if i:
            velocity += delta
            position += velocity
        else:
            position = delta
        yield position
    if cursor != len(blob):
        raise ValueError("Invalid coordinate length")


def render(source, destination):
    from PIL import Image, ImageDraw
    rows = fragments(Path(source))
    symbols = rows["$ion_symbol_table"]

    def read(key):
        payload = rows[key]
        if payload[:4] != b"\xe0\x01\x00\xea":
            raise ValueError("Expected binary Ion")
        return simpleion.loads(symbols + payload[4:], catalog=CATALOG)

    order = read("document_data" if "document_data" in rows else "metadata")["$169"]
    ids = next(group["$170"] for group in order if group["$178"] != "note_template_collection")
    if not 0 < len(ids) <= 1000:
        raise ValueError("Invalid page count")
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    counts = []
    for number, key in enumerate(ids, 1):
        page = read(key)
        w, h = page["nmdl.canvas_width"], page["nmdl.canvas_height"]
        scale = 2496 / max(w, h)
        image = Image.new("L", (round(w*scale), round(h*scale)), 255)
        draw = ImageDraw.Draw(image)
        seen = set()
        stack = list(reversed(page["$141"]))
        strokes = 0
        while stack:
            item = stack.pop()
            if "$176" in item:
                ref = item["$176"]
                if ref in seen:
                    raise ValueError("Repeated ink fragment")
                seen.add(ref)
                stack.extend(reversed(read(ref)["$146"]))
            stack.extend(reversed(item.get("$146", [])))
            if "nmdl.stroke_points" not in item:
                continue
            points = item["nmdl.stroke_points"]
            n = points["nmdl.num_points"]
            left, top = item["nmdl.stroke_bounds"][:2]
            xs = coordinates(points["nmdl.position_x"], n)
            ys = coordinates(points["nmdl.position_y"], n)
            line = [(round((left+x)*scale), round((top+y)*scale)) for x, y in zip(xs, ys, strict=True)]
            width = min(64, max(2, round(float(item["nmdl.thickness"])*scale)))
            draw.line(line, fill=0, width=width, joint="curve")
            radius = width // 2
            for x, y in (line[0], line[-1]):
                draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=0)
            strokes += 1
        image.save(destination / f"{number:04}.png")
        counts.append(strokes)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Convert a Kindle nbk or .nbk to ordered ink PNGs")
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("Choose a new or empty output directory")
    print("Strokes per page", render(args.source, args.output))
