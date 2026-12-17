"""LAN/Docker-reachable Streamable HTTP server for the Kindle snapshot."""
import json
from typing import Any

from mcp.types import ImageContent, TextContent
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from scribe_client import Scribe, settings

client = Scribe()
HOST = client.config.get("KINDLE_MCP_HOST") or "0.0.0.0"
PORT = int(client.config.get("KINDLE_MCP_PORT") or 8111)
if PORT in {8000, 8001, 8010, 8020, 8080, 8090, 8100} or not 1024 <= PORT <= 65535:
    raise ValueError("Choose an unreserved MCP port")
# DNS-rebinding protection stays on; any port is accepted for these names.
security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[f"{name}:*" for name in ("127.0.0.1", "localhost", "host.docker.internal")],
    allowed_origins=[f"http://{name}:*" for name in ("127.0.0.1", "localhost", "host.docker.internal")],
)
mcp = MCPServer("Kindle Scribe")


def reload_device():
    """Apply local device edits without changing the running HTTP listener."""
    with client.lock:
        fresh = settings()
        if client.config != fresh:
            client.apply_config(fresh)


@mcp.tool()
def get_scribe_status() -> dict:
    """Read cache age, counts and the last SFTP attempt without connecting."""
    reload_device()
    return client.status()


@mcp.tool()
def sync_scribe_snapshot(include_raw_nbk: bool = False) -> dict:
    """Refresh the local snapshot over SFTP. Optionally retain raw NBK files."""
    reload_device()
    return client.sync(include_raw_nbk)


@mcp.tool()
def list_scribe_notebooks(refresh: bool = False, include_book_margins: bool = False) -> dict:
    """List notebooks with human-readable titles. Book-margin containers (!!PDOC!!/!!EBOK!!) are
    only counted unless include_book_margins=True. Optionally sync first."""
    reload_device()
    return client.notebooks(refresh, include_book_margins)


@mcp.tool()
def list_recent_scribe_work(limit: int = 10, include_book_margins: bool = True) -> dict:
    """Fast live listing of the most recently modified notebooks and annotated PDFs (!!PDOC!!/!!EBOK!!)
    using one SSH stat pass instead of a full snapshot sync."""
    reload_device()
    return client.recent(limit, include_book_margins)


@mcp.tool()
def pull_scribe_notebook(notebook_id: str) -> dict:
    """Fetch one standalone notebook UUID or annotated PDF margin container (!!PDOC!!/!!EBOK!!) over read-only SFTP
    and render all handwritten pages for offline reads. Returns page_count, non_empty_pages and strokes_per_page."""
    reload_device()
    return client.pull(notebook_id)


@mcp.tool(structured_output=False)
def read_scribe_notebook_page(notebook_id: str, page: int = 1, include_base64: bool = False,
                              as_image: bool = True, refresh: bool = False) -> list[TextContent | ImageContent]:
    """Read a one-based page. Missing standalone pages are pulled automatically. Use refresh=True for live changes. With as_image=True the page is returned as an image
    block a vision model can transcribe, plus text metadata."""
    reload_device()
    info = client.page(notebook_id, page, include_base64, as_image, refresh)
    data = info.pop("image_data", None)
    blocks = [TextContent(type="text", text=json.dumps(info, ensure_ascii=False))]
    if data:
        blocks.append(ImageContent(type="image", data=data, mime_type="image/png"))
    return blocks


@mcp.tool()
def search_scribe_clippings(query: str = "", book: str = "", limit: int = 20) -> dict:
    """Filter cached highlights and notes by keyword and book title (up to 200 results)."""
    return client.search(query, book, limit)


ReviewInput = str | list[dict[str, Any]] | dict[str, Any]


@mcp.tool()
def get_scribe_upload_location(notebook_id_or_title: str) -> dict[str, Any]:
    """Resolve an ID or unique title to a documents folder and return its source and upload history."""
    return client.resolve_upload_location(notebook_id_or_title)


@mcp.tool()
def set_scribe_upload_location(notebook_id_or_title: str, remote_folder: str, collection_name: str = "") -> dict[str, Any]:
    """Pin a local destination under /mnt/us/documents. Does not modify Kindle collections."""
    return client.set_upload_location(notebook_id_or_title, remote_folder, collection_name)


@mcp.tool()
def push_scribe_review_pdf(notebook_id: str, page: int = 1, annotations_json: ReviewInput = "[]",
                           summary: str = "", corrections_json: ReviewInput = "[]",
                           practice_problems_json: ReviewInput = "[]", remote_folder: str = "",
                           filename: str = "", overwrite: bool = False,
                           ink_overlay_json: ReviewInput = "{}") -> dict[str, Any]:
    """Upload a graded PDF from cached ink. Accept objects, lists or JSON strings.
    Marks use x_pct,y_pct,w_pct,h_pct (0..1 from top left), label, comment, severity and render as
    padded dashed boxes with outer-margin [i] badges so the original answer is never covered.
    Multiple pages use [{page,question,annotations}] where optional question prints the full problem above the ink.
    Corrections use problem,question,mistake,fix,step_by_step.
    Practice uses prompt,hint,workspace_lines. Omit folder to reuse memory. Overwrite replaces a PDF.
    ink_overlay_json carries the student's earlier ink over: {"<pdf page>": "<folder>/NNNN.png"} using renders
    under cache/pdf_ink. Check ok and queued before reporting delivery.
    """
    reload_device()
    return client.push_review_pdf(notebook_id, page, annotations_json, summary, corrections_json,
                                  practice_problems_json, remote_folder, filename, overwrite,
                                  ink_overlay_json)


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host=HOST, port=PORT,
            streamable_http_path="/mcp", transport_security=security)
