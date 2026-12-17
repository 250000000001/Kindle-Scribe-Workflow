# Kindle Scribe Workflow (MCP Bridge + Local Ink & Graded PDF Pipeline)

A local Windows toolkit and **Model Context Protocol (MCP)** Streamable HTTP bridge for **Kindle Scribe** (tested on 2022 Scribe, firmware **5.20.1**) that turns your Scribe into a sub-1-minute closed-loop AI study and grading workflow:

1. **Discover** your latest handwritten notebook or annotated PDF margin container (`!!PDOC!!` / `!!EBOK!!`) in ~1 second via a single SSH `stat` pass.
2. **Pull & render** native KDF/Amazon Ion `.nbk` ink locally to crisp 300 PPI PNGs (no cloud export, no third-party converters).
3. **Read & grade** handwritten work with any vision-capable MCP client (Codex, Open WebUI, Antigravity, etc.).
4. **Build & push** an E-Ink-ready graded PDF back to the Scribe with:
   - **Full verbatim question callouts** (`QUESTION` box) printed directly above each marked work page,
   - **Padded dashed highlight boxes** with **outer-margin `[1]`, `[2]`, … badges** and light dotted leaders that never obscure original handwriting,
   - **Batched KaTeX math typesetting** (single headless Chrome/Edge pass for all LaTeX formulas),
   - Blank `"Your corrections"` pages, a cleanly divided `Review & worked solutions` section, and ruled `Practice` workspace pages for upcoming questions,
   - **Instant Kindle Library refresh** via `com.lab126.scanner reScanFile`.

---

## Workflow Architecture

```text
Kindle Scribe (Dropbear SSH/SFTP on :2022, LAN or Tailscale)
        │
        ├── list_recent_scribe_work()     ~1.3s  (single SSH stat + live cc.db title lookup)
        ├── pull_scribe_notebook()        ~2.2s  (SFTP nbk -> local KDF/Ion PNG renderer)
        ├── read_scribe_notebook_page()   <0.1s  (parallel MCP ImageContent blocks for non-empty pages)
        └── push_scribe_review_pdf()      ~3.5s  (batched KaTeX -> PDF 1.4 -> SFTP -> reScanFile)
        │
MCP Streamable HTTP Server (http://127.0.0.1:8111/mcp | http://host.docker.internal:8111/mcp)
        │
AI Agent + Agent Skill (skills/kindle-scribe-math/SKILL.md)
```

---

## Key Features

- **Fast discovery & native PDF-margin support:** Works seamlessly with both standalone notebooks (UUIDs) and handwritten ink written on top of PDFs/books (`!!PDOC!!` / `!!EBOK!!`), returning `non_empty_pages` and `strokes_per_page`.
- **Offline local ink conversion (`nbk.py`):** Decodes Kindle Scribe KDF SQLite wrappers and binary Amazon Ion coordinate streams completely offline.
- **E-Ink-optimized graded PDF builder (`pdf_review_builder.py` & `katex_render.py`):**
  - 1860 × 2480 300 PPI vector PDF 1.4 layout.
  - Batched headless Chromium/Edge KaTeX rendering (`render_many`) with content-hashed caching.
  - Padded dashed highlight rectangles + non-overlapping outer-margin badges so original student ink stays unobstructed.
  - Optional full `QUESTION` callout boxes above each marked page and inside worked solutions.
  - Unified top-edge vertical layout, subtle dividers between numbered corrections, and word-boundary wrapping.
- **Sticky multi-host failover (`scribe_client.py`):** Tries local LAN first (fast 3s timeout), fails over to direct Tailscale (`100.x.y.z:2022`), caches the working host for consecutive calls, and verifies SSH host keys against pinned fingerprints (`cache/known_hosts` or `KINDLE_SSH_HOST_FINGERPRINT`).
- **Companion utilities:**
  - `dns_shield.py` + `scripts/run-dns-shield-admin.ps1`: Temporary allowlist DNS proxy during initial setup.
  - `scribe_files.py` + `Browse Kindle.bat`: Tkinter wireless SFTP file browser.
  - `tailscale-kit/`: Userspace Tailscale scripts for direct Kindle-to-PC access away from home LAN.
  - `scripts/refresh_scribe_display.py` + `scripts/scribe_grid.lua`: Optional Dark Mode PDOC display dot-pattern watcher for 2022 Scribe.
  - `skills/kindle-scribe-math/SKILL.md`: Ready-to-use agent skill encoding the fast grading & PDF formatting workflow.

---

## Quickstart (Windows)

### 1. Prerequisites
- A jailbroken Kindle Scribe running Dropbear SSH/SFTP on port `2022` (see [Device Setup](#device-setup) below).
- Python **3.12+** on Windows.
- Optional (for crisp LaTeX math in graded PDFs): **Node.js** + **Google Chrome** or **Microsoft Edge**.

### 2. Install Python & KaTeX dependencies

```powershell
git clone https://github.com/250000000001/Kindle-Scribe-Workflow.git
cd Kindle-Scribe-Workflow

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Optional: install local KaTeX bundle for LaTeX math typesetting in graded PDFs
Push-Location katex_render
npm ci
Pop-Location
```

### 3. Configure `.env` and pin the Kindle host key

Copy `.env.example` to `.env` and fill in your Kindle IP address and SSH credentials (prefer an SSH private key outside the repo directory):

```powershell
Copy-Item .env.example .env
```

Or run `finish-kindle-setup.bat`, which opens `.env`, probes the Scribe over SSH, displays its SHA256 host key fingerprint for verification, pins it in `cache/known_hosts`, and pulls an initial snapshot.

### 4. Start the MCP server

```powershell
.\start-kindle-scribe-tool.bat
```

The Streamable HTTP MCP endpoint binds to port `8111` (configurable via `KINDLE_MCP_PORT`):

| Client | Transport | Default URL |
| --- | --- | --- |
| Codex / Antigravity / Local MCP clients | Streamable HTTP | `http://127.0.0.1:8111/mcp` |
| Open WebUI (Docker) | Streamable HTTP | `http://host.docker.internal:8111/mcp` |

DNS-rebinding protection restricts `Host` / `Origin` headers to `127.0.0.1:*`, `localhost:*`, and `host.docker.internal:*`. Keep this unauthenticated local service on a trusted network and never port-forward `8111` on your router.

**Optional auto-start at Windows login:**

```powershell
.\scripts\install-startup-shortcut.ps1
# Remove later with:
.\scripts\install-startup-shortcut.ps1 -Uninstall
```

### 5. Install the Agent Skill

Copy `skills/kindle-scribe-math/` into your workspace or agent's `.agents/skills/` directory so your AI assistant automatically follows the fast 3-call pull/grade/push workflow, dashed non-overlapping highlight conventions, and verbatim question embedding.

---

## MCP Tool Reference

The server exposes **10 tools**:

| Tool | Purpose |
| --- | --- |
| `list_recent_scribe_work(limit=10, include_book_margins=True)` | Fast live listing of the most recently modified notebooks and annotated PDFs (`!!PDOC!!` / `!!EBOK!!`) via a single SSH `stat` pass plus live `/var/local/cc.db` title lookup. |
| `pull_scribe_notebook(notebook_id)` | Download one standalone UUID or `!!PDOC!!` / `!!EBOK!!` margin container over read-only SFTP and render all pages locally. Returns `page_count`, `non_empty_pages`, and `strokes_per_page`. |
| `read_scribe_notebook_page(notebook_id, page=1, include_base64=False, as_image=True, refresh=False)` | Return text metadata plus an MCP `ImageContent` PNG block so vision models can read handwritten math at full resolution. |
| `push_scribe_review_pdf(...)` | Build a KaTeX-typeset graded PDF from cached ink, upload it atomically over SFTP, and trigger `com.lab126.scanner reScanFile`. |
| `get_scribe_status()` | Read local cache age, counts, and last connection trace without touching the network. |
| `sync_scribe_snapshot(include_raw_nbk=False)` | Full SFTP snapshot refresh, including `cache/title_map.json` and `cache/location_map.json` from `/var/local/cc.db`. |
| `list_scribe_notebooks(refresh=False, include_book_margins=False)` | List cached notebooks with human-readable titles. |
| `search_scribe_clippings(query="", book="", limit=20)` | Search cached highlights and notes from `My Clippings.txt`. |
| `get_scribe_upload_location(notebook_id_or_title)` | Inspect the resolved remote folder, source document directory, collections, version, and upload history. |
| `set_scribe_upload_location(notebook_id_or_title, remote_folder, collection_name="")` | Pin a destination folder under `/mnt/us/documents`. |

### Example `push_scribe_review_pdf` Payload

```json
{
  "notebook_id": "<full notebook ID or PDOC margin ID>",
  "annotations_json": [
    {
      "page": 1,
      "question": "Q3(b). Find all complex solutions to $(z - i)^6 = 64$ and sketch them on an Argand diagram.",
      "annotations": [
        {
          "x_pct": 0.12, "y_pct": 0.25, "w_pct": 0.35, "h_pct": 0.14,
          "severity": "Error",
          "label": "Missing shift & radius",
          "comment": "Keep $r = 64^{1/6} = 2$ and add $+i$: $z = i + 2e^{ik\\pi/3}$ for $k = 0,\\dots,5$."
        }
      ]
    }
  ],
  "summary": "Solid derivation of $\\theta = k\\pi/3$; see the two algebra/sketch fixes below.",
  "corrections_json": [
    {
      "problem": "Q3(b)  $(z - i)^6 = 64$",
      "question": "Find all complex solutions to $(z - i)^6 = 64$.",
      "mistake": "Dropped $r = 2$ and $+i$ on the final line.",
      "fix": "Write $z - i = 2e^{ik\\pi/3}$, hence $z = i + 2e^{ik\\pi/3}$.",
      "step_by_step": [
        "Set $z - i = re^{i\\theta}$ with $r > 0$.",
        "Equate moduli ($r^6 = 64 \\Rightarrow r = 2$) and arguments ($6\\theta = 2k\\pi \\Rightarrow \\theta = k\\pi/3$).",
        "Plot the 6 roots as a regular hexagon of radius $2$ centred at $(0, 1)$."
      ]
    }
  ],
  "practice_problems_json": [
    {
      "prompt": "Q5. Use De Moivre's theorem to prove $\\cos(3\\theta) = 4\\cos^3\\theta - 3\\cos\\theta$ and $\\sin(3\\theta) = 3\\sin\\theta - 4\\sin^3\\theta$.",
      "hint": "Expand $(\\cos\\theta + i\\sin\\theta)^3$ and equate real and imaginary parts.",
      "workspace_lines": 10
    }
  ],
  "remote_folder": "Graded",
  "filename": "ProblemSheet-Graded.pdf",
  "overwrite": false
}
```

### Standalone Offline Notebook Conversion

```powershell
.\.venv\Scripts\python.exe .\nbk.py .\example.nbk .\pages
```

---

## Device Setup

### 1. Stage over USB-C & Optional Temporary DNS Shield

1. Keep the Kindle in airplane mode and run `.\scripts\stage-usb-prep.ps1` to generate `staging\WIFI_NO_NET_PROBE`.
2. In **This PC -> Kindle Scribe -> Internal Storage**, delete any pending `update*.bin*` files and copy `WIFI_NO_NET_PROBE` (0 bytes, no extension) to the root.
3. Consult the [Kindle Modding Guide](https://kindlemodding.org/) to verify firmware compatibility for your model. If you want a temporary allowlist DNS proxy during setup, run `.\scripts\run-dns-shield-admin.ps1` in an Administrator PowerShell (note: DNS filtering alone cannot guarantee strict OTA isolation; enforce router-level egress blocks if you require full isolation).
4. Install Dropbear SSH/SFTP (e.g., `dropbear-ssh.sh` from [dropbear-ssh](https://github.com/akshaylahudkar/dropbear-ssh)) into `Internal Storage\documents\` and start it on port `2022`.

### 2. Optional Direct Tailscale Connection (Away from Home LAN)

`tailscale-kit/` lets the Kindle Scribe run Tailscale in userspace mode (no TUN device or boot hook required):

1. Download the official static Linux ARM (`arm`) binaries (`tailscale` and `tailscaled`) from [pkgs.tailscale.com/stable](https://pkgs.tailscale.com/stable/), verify their `.sha256`, and place them in `tailscale-kit/bin/`.
2. Generate a non-ephemeral auth key in your Tailscale admin console and save only the key on one line in `tailscale-kit/auth.key` (gitignored).
3. Copy `tailscale-kit/` to `Internal Storage\tailscale-kit` and copy `tailscale-kit\scripts\ts-*.sh` to `Internal Storage\documents`.
4. Launch `ts-start.sh` on the Kindle via your script launcher, check `ts-status.sh`, then remove `auth.key` from both copies after enrollment.
5. Configure Windows multi-host failover:

```powershell
.\.venv\Scripts\python.exe scribe_client.py --set-tailscale-ip 100.x.y.z --home-host 192.168.1.50:2022
```

### 3. Wireless File Browser & Dark Mode Dot Correction

- **Wireless file browser:** Double-click `Browse Kindle.bat` to browse and download files over the pinned SFTP session without exposing a new network service.
- **Dark Mode dot correction (2022 Scribe):** `start-kindle-scribe-tool.bat` starts `scripts/refresh_scribe_display.py --watch`, which runs `scripts/scribe_grid.lua` in memory over SSH (no firmware patches) to clear repeating gray grid artifacts on dark-mode PDOC pages. Disable anytime with:

```powershell
.\.venv\Scripts\python.exe scripts\refresh_scribe_display.py --disable
```

---

## Running Offline Tests

All unit tests run completely offline using ephemeral loopback sockets, mocked SSH/SFTP sessions, and an in-process HTTP client:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m py_compile dns_shield.py nbk.py scribe_client.py scribe_locations.py scribe_files.py katex_render.py pdf_review_builder.py server.py tests/test_kindle_tool.py tests/test_scribe_files.py
```

---

## Credits & References

This project builds on community reverse-engineering, Kindle modding tooling, and open-source libraries:

- **Kindle Scribe KDF / Notebook Format Research:**
  - [Scribe Notebook File Format Wiki (`calibre-kfx-input`)](https://github.com/kluyg/calibre-kfx-input/wiki/Scribe-Notebook-File-Format) — KDF wrapper structure, Amazon Ion fragments, and stroke coordinate decoding.
  - [Kindle Notebook PDF Converter (`rudolfstepan/kindle_notebook_pdf_converter`)](https://github.com/rudolfstepan/kindle_notebook_pdf_converter) — reference implementation for Kindle Scribe notebook parsing and rendering.
- **Kindle Modding & On-Device SSH / Networking:**
  - [Kindle Modding Guide (`kindlemodding.org`)](https://kindlemodding.org/) — community documentation and tooling for Kindle jailbreaks and script launchers.
  - [dropbear-ssh (`akshaylahudkar/dropbear-ssh`)](https://github.com/akshaylahudkar/dropbear-ssh) — Dropbear SSH/SFTP launcher script for Kindle.
  - [Tailscale](https://tailscale.com/) ([official static ARM builds](https://pkgs.tailscale.com/stable/)) — userspace WireGuard mesh networking for remote Scribe access.
- **Core Open-Source Libraries:**
  - [Model Context Protocol Python SDK (`modelcontextprotocol/python-sdk`)](https://github.com/modelcontextprotocol/python-sdk) (MIT)
  - [KaTeX](https://katex.org/) (MIT) — fast math typesetting for graded PDFs
  - [amazon-ion (`amazon-ion/ion-python`)](https://github.com/amazon-ion/ion-python) (Apache-2.0) — binary Amazon Ion decoding
  - [Paramiko](https://www.paramiko.org/) (LGPL-2.1) — SSHv2 & SFTP transport
  - [Pillow](https://python-pillow.org/) (MIT-CMU) — image rendering and bitmap processing
  - [python-dotenv](https://github.com/theskumar/python-dotenv) (BSD-3-Clause) — local `.env` configuration loading
  - [PyMuPDF](https://pymupdf.readthedocs.io/) (optional, only used by `scripts/preview_review.py` for local dry-run raster previews)

---

## License

Released under the [MIT License](LICENSE). Third-party tools and binaries referenced above remain under their respective licenses.
