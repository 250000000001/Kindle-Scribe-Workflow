"""Dry-run a Scribe review PDF: build it locally (never uploads) and rasterise every page to PNG.

Usage (from D:\kindle-scribe-tool):
  .venv\Scripts\python.exe scripts\preview_review.py <notebook_id> <annotations.json> [--summary "..."]
annotations.json is the same value you would pass as annotations_json to push_scribe_review_pdf
(a [{page, annotations:[...]}] list). Output: cache/preview/<notebook_id>/page-NN.png plus preview.pdf.
Look at the PNGs before calling push_scribe_review_pdf.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "preview_deps")]

from pdf_review_builder import build_review_pdf  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("notebook_id")
    ap.add_argument("annotations")
    ap.add_argument("--summary", default="")
    ap.add_argument("--dpi", type=int, default=60)
    ap.add_argument("--ink-overlay", default="", help='JSON {"<pdf page>": "folder/NNNN.png"} under cache/pdf_ink')
    a = ap.parse_args()
    groups = json.loads(Path(a.annotations).read_text(encoding="utf-8"))
    entries = []
    for g in groups:
        png = ROOT / "cache" / "rendered" / a.notebook_id / f"{int(g['page']):04d}.png"
        if not png.exists():
            sys.exit(f"missing rendered page {png}: pull_scribe_notebook first")
        entries.append(dict(page=int(g["page"]), png_path=str(png),
                            question=g.get("question", ""), annotations=g.get("annotations", [])))
    overlays = {int(k): ROOT / "cache" / "pdf_ink" / n for k, n in json.loads(a.ink_overlay or "{}").items()}
    pdf, count = build_review_pdf(a.notebook_id, "Preview", entries, a.summary, ink_overlays=overlays)
    out = ROOT / "cache" / "preview" / a.notebook_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "preview.pdf").write_bytes(pdf)
    import fitz  # PyMuPDF, vendored in preview_deps (not part of the server's runtime)
    with fitz.open(out / "preview.pdf") as doc:
        for i, page in enumerate(doc, 1):
            page.get_pixmap(dpi=a.dpi).save(out / f"page-{i:02}.png")
    print(f"{count} pages -> {out}")


if __name__ == "__main__":
    main()
