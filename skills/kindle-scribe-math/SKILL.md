---
name: kindle-scribe-math
description: Read, transcribe, check or grade handwritten mathematics from a Kindle Scribe notebook or local nbk file. Use for Scribe homework, problem sheets, handwritten proofs and Argand sketches. Skip for ordinary math questions without notebook material.
---

# Read handwritten mathematics

Use the registered `kindle-scribe` MCP server. The default local endpoint is `http://127.0.0.1:8111/mcp` and the Docker Open WebUI endpoint is `http://host.docker.internal:8111/mcp` (Streamable HTTP). Keep notebook conversion local and credentials private. Never inspect `.env` or upload a private notebook to a third-party converter.

## Fast path for latest work (under 1 minute)

1. Call `list_recent_scribe_work(limit=5, include_book_margins=True)` to find the most recently modified notebook or annotated PDF (`!!PDOC!!` / `!!EBOK!!`) in ~1 second—avoid `sync_scribe_snapshot()` unless you need a full catalogue rebuild, and never use `include_raw_nbk=True` over a hotspot.
2. Call `pull_scribe_notebook(notebook_id="<full ID>")` once. This works for both standalone UUIDs and `!!PDOC!!`/`!!EBOK!!` PDF-margin notebooks, caches every rendered page, and returns `page_count`, `non_empty_pages`, `strokes_per_page`, and `last_modified`.
3. Call `read_scribe_notebook_page(notebook_id="<full ID>", page=p, as_image=True)` **in parallel** for only the pages in `non_empty_pages` (skip 0-stroke pages and single-stroke stray marks unless suspect). Leave `include_base64=False` and `refresh=False`.
4. To deliver a graded PDF back to the Scribe, call `push_scribe_review_pdf` directly on the pulled `notebook_id` (passing only the pages you want included in `annotations_json`). KaTeX blocks batch-render in a single headless browser pass, and upload triggers `com.lab126.scanner reScanFile` so the PDF appears in the Scribe Library immediately.

## Graded PDF layout & annotations

- **Dashed, non-overlapping highlights:** `push_scribe_review_pdf` renders each annotation as a **dashed** rectangle padded outward from `(x_pct, y_pct, w_pct, h_pct)` and places the `[i]` badge in the outer margin with a light dotted leader, so the highlight never obscures the student's handwriting. Still give each bounding box clean breathing room around the targeted line or step and avoid overlapping boxes when multiple issues appear on one page.
- **Include full questions inside the paper (rendered with KaTeX):** Always embed the complete, verbatim question text from the source problem sheet rather than bare question numbers, and **format every mathematical symbol, expression, and equation in `$...$` / `$$...$$` LaTeX** (e.g., `$(z - i)^6 = 64$`, `$\cos(3\theta) = 4\cos^3\theta - 3\cos\theta$`, `$\omega = e^{2\pi i k / n}$`) so `push_scribe_review_pdf` batch-renders the original problems with KaTeX instead of falling back to plain ASCII text (`cos(3 theta)`, `w^(n-1)`, `z_bar`):
  - Pass `"question": "<full KaTeX-formatted question statement for this page>"` on every page entry in `annotations_json` (`[{"page": p, "question": "...", "annotations": [...]}]`) so it prints in a KaTeX `QUESTION` box directly above the marked handwritten work.
  - Pass `"question": "<full KaTeX-formatted question statement>"` on items in `corrections_json` when showing worked solutions.
  - Put the full verbatim, KaTeX-formatted question text (all subparts and conditions) into `"prompt"`—and KaTeX math into `"hint"`—for every upcoming workspace page in `practice_problems_json`.
- **Clean typography & spacing:** Keep `$...$` LaTeX consistent across all annotations, `summary`, `corrections_json` (`problem`, `question`, `mistake`, `fix`, `step_by_step`), and `practice_problems_json` (`prompt`, `hint`)—KaTeX blocks are prewarmed in a single headless browser pass (`render_many`), so using KaTeX everywhere adds negligible overhead. For `practice_problems_json`, choose `workspace_lines` to fit whole pages cleanly (~10 lines for 1 page after a prompt, ~24–25 lines for 2 full pages) rather than 12–14 lines that spill 1–2 orphan lines onto an extra page.

## Choose the right notebook

- Prefer `list_recent_scribe_work()` for live discovery. Call `list_scribe_notebooks()` only for the cached index. Match the full ID. Standalone titles may look like `Notebook <prefix>`. Book margins are hidden in `list_scribe_notebooks` unless `include_book_margins=True`.
- Subsequent work written directly onto previously graded PDFs lives in their corresponding `!!PDOC!!PDOC!!notebook` containers. Always check `list_recent_scribe_work()` for the newest file rather than assuming an older UUID.
- If a live pull fails, read existing pages without refresh and disclose that they may be stale. For cache-only requests, avoid pulls, refreshes and reads with `needs_pull=true` or zero cached pages. Inspect the local rendered files directly if needed.
- If MCP tools are stale or an image block is omitted, inspect the local rendered PNG at `<repo>/cache/rendered/<ID>/0001.png`. Check tool discovery before concluding the bridge only supports thumbnails.

## Convert a local notebook

Use the project virtual environment with a trusted extensionless `nbk` or `.nbk` file. Replace the example input with the actual path and choose an empty or new destination.

```powershell
.\.venv\Scripts\python.exe .\nbk.py 'path\to\notebook.nbk' .\_tmp\math-pages
```

Read the numbered PNGs in order and remove temporary files after use. The converter draws black ink on white. Templates, colors, embedded material and moved selections may be missing or inaccurate. Check unexpected gaps and zero-stroke pages. Request a specific missing page or PDF only if the rendered evidence is insufficient.

## Check the work

Match question numbers to the actual assignment. Distinguish student work from reference notes. Follow continuations and later corrections across pages. Check signs, powers, conjugates and angle conventions at full resolution. Cite the page and subpart for each correction. Separate a correct result from a complete proof, especially when full sentences are required. Flag ambiguous symbols and unverified parts explicitly. Never invent a grade from a thumbnail, missing question or unreadable line.
