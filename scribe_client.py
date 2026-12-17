"""Kindle snapshots and scoped PDF review uploads."""
import argparse
import base64
from contextlib import ExitStack, contextmanager, closing
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import struct
import tempfile
from threading import RLock
import time

from dotenv import dotenv_values
import paramiko
import nbk
from uuid import uuid4
import scribe_locations as locations
from pdf_review_builder import build_review_pdf

ROOT = Path(__file__).resolve().parent
BOOKS = "/mnt/us/.notebooks"
CLIPS = "/mnt/us/documents/My Clippings.txt"
LOCAL = Path("clippings/My Clippings.txt")
DATABASES = {".sqlite", ".sqlite3", ".db", ".db3"}
PNG = b"\x89PNG\r\n\x1a\n"
CCDB = "/var/local/cc.db"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
BOOK_MARGIN_ID = re.compile(r"^[A-Za-z0-9._!-]{1,160}$")
SYSTEM_FOLDERS = {"clipboard", "page_cache", "thumbnails"}
BOOK_MARKERS = ("!!PDOC!!", "!!EBOK!!")
RESERVED_PORTS = {8000, 8001, 8010, 8020, 8080} | set(range(8090, 8101))
TAILSCALE_NET = ipaddress.IPv4Network("100.64.0.0/10")
RFC1918_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("127.0.0.0/8"),
)
HOST_LABEL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def key_fingerprint(key):
    """Return OpenSSH-style SHA256 fingerprint for a Paramiko PKey."""
    digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")
    return "SHA256:" + digest


def normalize_fingerprint(value):
    """Normalize a SHA256 SSH host key fingerprint string."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.upper().startswith("SHA256:"):
        body = raw.split(":", 1)[1].strip().rstrip("=")
    else:
        body = raw.rstrip("=")
    if not body or not re.fullmatch(r"[A-Za-z0-9+/]+", body):
        raise ValueError(f"Invalid SHA256 SSH fingerprint format: {value!r}")
    return "SHA256:" + body


def parse_fingerprints(raw):
    """Parse one or more comma/whitespace-separated SHA256 fingerprints."""
    if not raw:
        return set()
    items = [part.strip() for part in re.split(r"[\s,]+", str(raw).strip()) if part.strip()]
    return {normalize_fingerprint(item) for item in items}


def validate_host_port(host, port):
    """Validate an SSH target host (IPv4 or safe hostname) and unreserved port."""
    host = (host or "").strip()
    if not host or len(host) > 253:
        raise ValueError(f"Invalid SSH host: {host!r}")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        if not HOST_LABEL_RE.fullmatch(host):
            raise ValueError(f"Invalid SSH host: {host!r}")
    if not isinstance(port, int) or not 1 <= port <= 65535 or port in RESERVED_PORTS:
        raise ValueError(f"Invalid SSH port: {port!r}")
    return host, port


def parse_hosts(cfg, default_port=2022):
    """Parse ordered (host, port) failover endpoints from KINDLE_HOSTS or KINDLE_HOST/KINDLE_PORT."""
    raw_hosts = (cfg.get("KINDLE_HOSTS") or "").strip()
    endpoints = []
    if raw_hosts:
        for token in raw_hosts.split(","):
            item = token.strip()
            if not item:
                continue
            if ":" in item:
                host_part, port_part = item.rsplit(":", 1)
                port_val = int(port_part.strip())
            else:
                host_part, port_val = item, default_port
            endpoints.append((host_part.strip(), port_val))
    else:
        single_host = (cfg.get("KINDLE_HOST") or "").strip()
        if single_host:
            endpoints.append((single_host, default_port))
    return endpoints


def is_remote_host(host, index=0):
    """Return True for Tailscale (100.64.0.0/10, .ts.net), non-first, or non-LAN endpoints."""
    if index > 0:
        return True
    lower = (host or "").strip().lower()
    if lower.endswith(".ts.net"):
        return True
    try:
        addr = ipaddress.IPv4Address(lower)
    except ValueError:
        return True
    if addr in TAILSCALE_NET:
        return True
    return not any(addr in net for net in RFC1918_NETS)


def known_host_fingerprints(known_path):
    """Extract all SHA256 fingerprints already trusted in cache/known_hosts."""
    fps = set()
    if not known_path or not Path(known_path).exists():
        return fps
    hk = paramiko.HostKeys()
    hk.load(str(known_path))
    for host_entries in hk.values():
        for key in host_entries.values():
            fps.add(key_fingerprint(key))
    return fps


def sanitize_error(exc, secrets_to_scrub=()):
    """Produce a short, credential-free error description."""
    msg = str(exc).strip()
    for secret in secrets_to_scrub:
        if secret and secret in msg:
            msg = msg.replace(secret, "[REDACTED]")
    if msg:
        if len(msg) > 200:
            msg = msg[:197] + "..."
        return f"{type(exc).__name__}: {msg}"
    return type(exc).__name__


def kind_of(name):
    """book_margin | notebook | system (infrastructure folders, never listed)."""
    if any(m in name for m in BOOK_MARKERS):
        return "book_margin"
    if name.startswith(".") or name in SYSTEM_FOLDERS:
        return "system"
    return "notebook"


def valid_notebook_id(notebook_id):
    """Accept standalone UUIDs and safe !!PDOC!! / !!EBOK!! margin container IDs."""
    if not isinstance(notebook_id, str):
        return False
    if UUID.fullmatch(notebook_id):
        return True
    return (kind_of(notebook_id) == "book_margin"
            and bool(BOOK_MARGIN_ID.fullmatch(notebook_id))
            and ".." not in notebook_id)


def alias_keys(notebook_id):
    """Candidate lookup keys in title_map/location_map (handles !!PDOC!!PDOC!!notebook -> *<key>!!PDOC!!notebook)."""
    keys = [notebook_id]
    for marker in ("!!PDOC!!PDOC!!notebook", "!!EBOK!!EBOK!!notebook"):
        if notebook_id.endswith(marker):
            base = notebook_id[:-len(marker)]
            kind = "PDOC" if "PDOC" in marker else "EBOK"
            keys.extend([f"*{base}!!{kind}!!notebook", f"{base}!!{kind}!!notebook", f"*{base}", base])
            break
    else:
        for marker in ("!!PDOC!!notebook", "!!EBOK!!notebook"):
            if notebook_id.endswith(marker):
                base = notebook_id[:-len(marker)]
                keys.extend([f"*{notebook_id}", f"*{base}", base])
                break
    return keys


def build_title_map(db_path):
    """Map notebook/book identifiers to titles using the read-only cc.db catalogue."""
    catalogue = locations.discover(Path(db_path))
    return {key: info["title"] for key, info in catalogue.items() if info.get("title")}


def settings():
    return dotenv_values(ROOT / ".env", interpolate=False)


def timestamp(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t, timezone.utc).isoformat()


def parse_clippings(text):
    entries = []
    for block in re.split(r"(?m)^==========[ \t]*\r?$", text.lstrip("\ufeff")):
        lines = block.strip().splitlines()
        if len(lines) < 2:
            continue
        title, _, author = lines[0].strip().rpartition(" (")
        if not title or not author.endswith(")"):
            title, author = lines[0].strip(), ""
        meta = lines[1]
        kind = re.search(r"\b(Highlight|Note|Bookmark|Clipping)\b", meta, re.I)
        loc = re.search(r"\b(?:Location|Loc\.?)\s*#?([\d,-]+)", meta, re.I)
        page = re.search(r"\bpage\s+([\w-]+)", meta, re.I)
        date = re.search(r"Added on\s+(.+)", meta, re.I)
        entries.append(dict(title=title, author=author[:-1],
                            type=kind[1].lower() if kind else "unknown",
                            location=loc[1] if loc else "", page=page[1] if page else "",
                            date=date[1].strip() if date else "",
                            text="\n".join(lines[2:]).strip()))
    return entries


def metadata_title(path, book_id):
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text("utf-8-sig"))
            if isinstance(data, dict):
                for obj in (data, data.get("metadata"), data.get("notebook"), data.get(book_id)):
                    if isinstance(obj, dict):
                        for k in ("title", "notebookTitle", "notebookName", "name"):
                            if isinstance(obj.get(k), str) and obj[k].strip():
                                return obj[k].strip()
        else:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                    if not re.fullmatch(r"\w+", table):
                        continue
                    cols = {r[1].lower() for r in db.execute(f'PRAGMA table_info("{table}")')}
                    field = next((k for k in ("title", "notebook_title", "name") if k in cols), None)
                    ident = next((k for k in ("notebook_id", "id") if k in cols), None)
                    if field:
                        sql = f'SELECT "{field}" FROM "{table}"'
                        row = db.execute(sql + f' WHERE "{ident}"=? LIMIT 1', (book_id,)).fetchone() if ident else None
                        if not row and path.parent.name == book_id:
                            row = db.execute(sql + " LIMIT 1").fetchone()
                    elif {"key", "value"} <= cols and path.parent.name == book_id:
                        row = db.execute(f"""SELECT value FROM "{table}" WHERE lower(key)='title' LIMIT 1""").fetchone()
                    else:
                        continue
                    if row and isinstance(row[0], str) and row[0].strip():
                        return row[0].strip()
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        pass
    return None


def natural(value):
    return [int(x) if x.isdigit() else x.casefold() for x in re.split(r"(\d+)", str(value))]


def images(folder):
    pages = {}
    for file in sorted(folder.rglob("*.png"), key=natural):
        # Prefer a full render to a same-stem thumbnail.
        key = file.stem.casefold()
        if key not in pages or "thumb" in str(pages[key].relative_to(folder)).lower():
            pages[key] = file
    return [pages[k] for k in sorted(pages, key=natural)]


def walk(sftp, remote, relative=Path(), depth=0):
    if depth > 24:
        raise ValueError("Excessive directory depth")
    for entry in sftp.listdir_attr(remote):
        name = entry.filename
        if (not name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
                or name.endswith((" ", ".")) or Path(name).is_reserved()):
            raise ValueError("Invalid Windows path component")
        path = relative / name
        if stat.S_ISDIR(entry.st_mode):
            yield path, None
            yield from walk(sftp, remote + "/" + name, path, depth + 1)
        elif stat.S_ISREG(entry.st_mode):
            yield path, entry


class ConfirmKey(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        fp = key_fingerprint(key)
        print(hostname, key.get_name(), fp)
        if input("Verified this fingerprint independently? Type yes to trust: ") != "yes":
            raise paramiko.SSHException("Unverified key")
        client.get_host_keys().add(hostname, key.get_name(), key)


class PinnedFingerprintPolicy(paramiko.MissingHostKeyPolicy):
    """Accept an unindexed failover host ONLY if its SHA256 host key matches a pinned/trusted Kindle key."""

    def __init__(self, expected_fingerprints, *, allow_confirm_if_empty=False):
        self.expected_fingerprints = tuple(sorted(expected_fingerprints))
        self.allow_confirm_if_empty = allow_confirm_if_empty

    def missing_host_key(self, client, hostname, key):
        presented = key_fingerprint(key)
        if not self.expected_fingerprints:
            if self.allow_confirm_if_empty:
                ConfirmKey().missing_host_key(client, hostname, key)
                return
            raise paramiko.SSHException(
                f"No pinned SSH host fingerprint or trusted known_hosts key for {hostname} "
                f"(presented {presented}). Run --probe or configure KINDLE_SSH_HOST_FINGERPRINT."
            )
        if any(hmac.compare_digest(presented, expected) for expected in self.expected_fingerprints):
            client.get_host_keys().add(hostname, key.get_name(), key)
            return
        expected_list = ", ".join(self.expected_fingerprints)
        raise paramiko.SSHException(
            f"SSH host key fingerprint mismatch for {hostname}: "
            f"presented {presented}, expected {expected_list}"
        )


def review_items(value):
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("Expected an object or list of objects")
    return value


def remote_info(sftp, path):
    try:
        return sftp.lstat(path)
    except FileNotFoundError:
        return None


def mkdir_p(sftp, folder):
    path = locations.DOCS
    for part in [""] + locations.folder_path(folder).removeprefix(path).strip("/").split("/"):
        if part:
            path += "/" + part
        info = remote_info(sftp, path)
        if info is None:
            sftp.mkdir(path)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("Remote path contains a symlink or non-directory")


def upload_verified(sftp, remote, pdf, replace):
    # Stage beside the destination so incomplete transfers never replace a good review.
    staging = remote.rsplit("/", 1)[0] + "/.review-" + uuid4().hex + ".part"
    try:
        with sftp.file(staging, "wx") as stream:
            stream.write(pdf)
        if not pdf or sftp.stat(staging).st_size != len(pdf):
            raise IOError("Incomplete PDF transfer")
        if replace:
            sftp.posix_rename(staging, remote)
        else:
            sftp.rename(staging, remote)
        if sftp.stat(remote).st_size != len(pdf):
            raise IOError("PDF size mismatch")
    except Exception:
        try:
            sftp.remove(staging)
        except (OSError, paramiko.SSHException):
            pass
        raise


class Scribe:
    def __init__(self, cache=ROOT / "cache"):
        self.cache = Path(cache)
        self.lock = RLock()
        self.apply_config(settings())

    def apply_config(self, cfg):
        """Apply parsed configuration dictionary to this Scribe instance."""
        self.config = dict(cfg)
        default_port = int(self.config.get("KINDLE_PORT") or 2022)
        self.hosts = parse_hosts(self.config, default_port=default_port)
        self.host = self.hosts[0][0] if self.hosts else ""
        self.port = self.hosts[0][1] if self.hosts else default_port
        self.max_png = int(self.config.get("KINDLE_MAX_PNG_BYTES") or 2097152)
        legacy_timeout = self.config.get("KINDLE_CONNECT_TIMEOUT")
        has_multi = bool((self.config.get("KINDLE_HOSTS") or "").strip())
        if self.config.get("KINDLE_HOME_CONNECT_TIMEOUT"):
            self.home_timeout = float(self.config["KINDLE_HOME_CONNECT_TIMEOUT"])
        elif not has_multi and legacy_timeout:
            self.home_timeout = float(legacy_timeout)
        else:
            self.home_timeout = 3.0
        if self.config.get("KINDLE_REMOTE_CONNECT_TIMEOUT"):
            self.remote_timeout = float(self.config["KINDLE_REMOTE_CONNECT_TIMEOUT"])
        else:
            self.remote_timeout = max(12.0, float(legacy_timeout)) if legacy_timeout else 12.0
        self.pinned_fingerprints = parse_fingerprints(self.config.get("KINDLE_SSH_HOST_FINGERPRINT"))
        self.sticky_ttl = float(self.config.get("KINDLE_STICKY_HOST_TTL") or 300.0)
        self._sticky_host = None
        self._sticky_until = 0.0

    def timeout_for(self, host, index=0):
        return self.remote_timeout if is_remote_host(host, index) else self.home_timeout

    def trusted_fingerprints(self, known_path):
        """Return pinned fingerprints from env, falling back to trusted keys in cache/known_hosts."""
        if self.pinned_fingerprints:
            return set(self.pinned_fingerprints)
        return known_host_fingerprints(known_path)

    @contextmanager
    def session(self, probe=False, trace=None):
        cfg = self.config
        key = cfg.get("KINDLE_KEY_PATH") or None
        password = cfg.get("KINDLE_PASSWORD") or None
        if not self.hosts or not (key or password):
            raise ValueError("Configure .env")
        endpoints = [validate_host_port(h, p) for h, p in self.hosts]
        indexed_endpoints = list(enumerate(endpoints))
        if (not probe and self._sticky_host in endpoints
                and time.monotonic() < self._sticky_until):
            sticky_idx = endpoints.index(self._sticky_host)
            indexed_endpoints = [indexed_endpoints[sticky_idx]] + [
                pair for i, pair in enumerate(indexed_endpoints) if i != sticky_idx
            ]
        self.cache.mkdir(parents=True, exist_ok=True)
        known = self.cache / "known_hosts"
        expected_fps = self.trusted_fingerprints(known)
        attempts = trace["attempted_hosts"] if trace is not None and "attempted_hosts" in trace else []
        if trace is not None:
            trace["attempted_hosts"] = attempts
            trace["active_host"] = None

        with ExitStack() as stack:
            connected_sftp = None
            last_exc = None

            for index, (host, port) in indexed_endpoints:
                endpoint = f"{host}:{port}"
                timeout = self.timeout_for(host, index)
                attempt_stack = ExitStack()
                try:
                    ssh = attempt_stack.enter_context(paramiko.SSHClient())
                    if known.exists():
                        ssh.load_host_keys(str(known))
                    ssh.set_missing_host_key_policy(
                        PinnedFingerprintPolicy(expected_fps, allow_confirm_if_empty=probe)
                    )
                    ssh.connect(
                        host,
                        port=port,
                        username=cfg.get("KINDLE_USER") or "root",
                        password=password,
                        key_filename=str(ROOT / key) if key else None,
                        timeout=timeout,
                        auth_timeout=max(timeout, 6.0),
                        banner_timeout=timeout,
                        channel_timeout=max(timeout, 10.0),
                        allow_agent=False,
                        look_for_keys=False,
                    )
                    # If explicit KINDLE_SSH_HOST_FINGERPRINT is set, verify the presented key even for
                    # hosts already present in known_hosts (when using a real Paramiko PKey).
                    transport = ssh.get_transport()
                    remote_key = transport.get_remote_server_key() if transport else None
                    if self.pinned_fingerprints and isinstance(remote_key, paramiko.PKey):
                        presented = key_fingerprint(remote_key)
                        if not any(hmac.compare_digest(presented, fp) for fp in self.pinned_fingerprints):
                            expected_list = ", ".join(sorted(self.pinned_fingerprints))
                            raise paramiko.SSHException(
                                f"SSH host key fingerprint mismatch for {endpoint}: "
                                f"presented {presented}, expected {expected_list}"
                            )
                    if probe:
                        ssh.save_host_keys(str(known))
                    sftp = attempt_stack.enter_context(ssh.open_sftp())
                    sftp.get_channel().settimeout(max(timeout, 12.0))
                    self._sticky_host = (host, port)
                    self._sticky_until = time.monotonic() + self.sticky_ttl
                    attempts.append({"host": host, "port": port, "endpoint": endpoint, "ok": True, "error": None})
                    if trace is not None:
                        trace["active_host"] = endpoint
                    stack.push(attempt_stack.pop_all())
                    connected_sftp = sftp
                    break
                except Exception as exc:
                    attempt_stack.close()
                    if self._sticky_host == (host, port):
                        self._sticky_host = None
                    last_exc = exc
                    attempts.append({
                        "host": host,
                        "port": port,
                        "endpoint": endpoint,
                        "ok": False,
                        "error": sanitize_error(exc, (password,)),
                    })

            if connected_sftp is None:
                raise last_exc if last_exc is not None else ConnectionError("No Kindle endpoints reachable")

            yield connected_sftp

    def probe(self):
        trace = {"active_host": None, "attempted_hosts": []}
        with self.session(True, trace=trace) as sftp:
            for item in trace["attempted_hosts"]:
                if not item["ok"]:
                    print(f"Failover skipped {item['endpoint']}: {item['error']}")
            print(f"SFTP connected via {trace['active_host']}.", BOOKS)
            for i, (path, entry) in enumerate(walk(sftp, BOOKS)):
                if i >= 100:
                    print("Showing first 100 entries")
                    break
                print(path.as_posix(), entry.st_size if entry else "<dir>")

    def download(self, stage, raw, trace=None):
        target = stage / LOCAL
        target.parent.mkdir()
        books = stage / "notebooks"
        books.mkdir()
        counts = dict(notebooks=0, png=0, metadata=0, nbk=0, clippings_files=0)
        with self.session(trace=trace) as sftp:
            try:
                sftp.get(CLIPS, str(target))
                counts["clippings_files"] = 1
            except FileNotFoundError:
                if (self.cache / LOCAL).exists():
                    raise
                target.unlink(missing_ok=True)
            discovered = {}
            try:
                sftp.get(CCDB, str(stage / "cc.db"))
                discovered = locations.discover(stage / "cc.db")
                titles = {key: info["title"] for key, info in discovered.items() if info.get("title")}
                (stage / "title_map.json").write_text(json.dumps(titles, ensure_ascii=False, indent=1), "utf-8")
                counts["title_map"] = len(titles)
            except (OSError, sqlite3.Error):
                (stage / "cc.db").unlink(missing_ok=True)
                counts["title_map"] = 0
            for path, attr in walk(sftp, BOOKS):
                dest = books / path
                if attr is None:
                    dest.mkdir()
                    counts["notebooks"] += int(len(path.parts) == 1)
                    continue
                ext = path.suffix.lower()
                if ext in DATABASES | {".json"}:
                    category = "metadata"
                elif ext == ".png":
                    category = "png"
                elif raw and (ext == ".nbk" or path.name == "nbk"):
                    category = "nbk"
                else:
                    continue
                sftp.get(BOOKS + "/" + path.as_posix(), str(dest))
                if attr.st_size is not None and dest.stat().st_size != attr.st_size:
                    raise IOError("Incomplete transfer")
                if attr.st_mtime:
                    os.utime(dest, (attr.st_mtime, attr.st_mtime))
                counts[category] += 1
        records = locations.merge(self.cache, discovered, books.iterdir())
        (stage / "location_map.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), "utf-8")
        counts["location_map"] = len(records)
        return counts

    def sync(self, include_raw_nbk=False):
        with self.lock:
            self.cache.mkdir(parents=True, exist_ok=True)
            report = self.last_result()
            report["last_attempt"] = timestamp()
            trace = {"active_host": None, "attempted_hosts": []}
            temp_root = ROOT / "_tmp"
            temp_root.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=temp_root) as scratch:
                stage = Path(scratch)
                try:
                    counts = self.download(stage, include_raw_nbk, trace=trace)
                except Exception as exc:
                    report.update(
                        reachable=False,
                        result="offline or sync failed, cache retained",
                        error=type(exc).__name__,
                        active_host=None,
                        attempted_hosts=trace["attempted_hosts"],
                    )
                else:
                    # Publish only after the complete SFTP session succeeded.
                    moved, published = [], []
                    try:
                        artifacts = ["notebooks", "clippings", "location_map.json"]
                        if (stage / "title_map.json").exists():
                            artifacts.append("title_map.json")
                        for name in artifacts:
                            current = self.cache / name
                            if current.exists():
                                current.rename(stage / ("old-" + name))
                                moved.append(name)
                            (stage / name).rename(current)
                            published.append(name)
                    except OSError:
                        for name in published:
                            (self.cache / name).rename(stage / name)
                        for name in moved:
                            (stage / ("old-" + name)).rename(self.cache / name)
                        raise
                    report.update(
                        last_sync=timestamp(),
                        reachable=True,
                        result="ok",
                        error=None,
                        files=counts,
                        active_host=trace["active_host"],
                        attempted_hosts=trace["attempted_hosts"],
                    )
                pending = stage / "status"
                pending.write_text(json.dumps(report, indent=2), encoding="utf-8")
                pending.replace(self.cache / "sync_status.json")
            return report

    def last_result(self):
        try:
            return json.loads((self.cache / "sync_status.json").read_text("utf-8"))
        except (OSError, ValueError):
            return dict(last_sync=None, reachable=None, result="never synced",
                        active_host=None, attempted_hosts=[])

    def status(self):
        with self.lock:
            report = self.last_result()
            last = report.get("last_sync")
            age = int(time.time() - datetime.fromisoformat(last).timestamp()) if last else None
            return dict(
                host=self.host,
                port=self.port,
                hosts=[f"{h}:{p}" for h, p in self.hosts],
                active_host=report.get("active_host"),
                attempted_hosts=report.get("attempted_hosts", []),
                age_seconds=age,
                sync=report,
                notebook_count=len(self.folders()),
                clipping_count=len(self.clippings()),
            )

    def folders(self):
        root = self.cache / "notebooks"
        return sorted((p for p in root.glob("*") if p.is_dir() and not p.is_symlink()), key=natural)

    def title_map(self):
        try:
            data = json.loads((self.cache / "title_map.json").read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def page_files(self, folder):
        if valid_notebook_id(folder.name):
            rendered = self.cache / "rendered" / folder.name
            if rendered.is_dir():
                pages = sorted(rendered.glob("*.png"))
                if pages:
                    return pages
        return images(folder)

    def _lookup_title_and_location(self, notebook_id, titles=None, records=None):
        titles = self.title_map() if titles is None else titles
        records = locations.read_map(self.cache) if records is None else records
        title = None
        source_pdf = None
        for key in alias_keys(notebook_id):
            if not title and titles.get(key):
                title = titles[key]
            rec = records.get(key)
            if isinstance(rec, dict):
                if not title and rec.get("title"):
                    title = rec["title"]
                if not source_pdf and rec.get("p_location"):
                    source_pdf = rec["p_location"]
        return title, source_pdf

    def recent(self, limit=10, include_book_margins=True):
        """Fast live listing of the most recently modified notebooks and PDF annotations via one SSH stat pass."""
        limit = max(1, min(int(limit), 50))
        with self.lock:
            trace = {"active_host": None, "attempted_hosts": []}
            rows = []
            titles = self.title_map()
            records = locations.read_map(self.cache)
            try:
                with self.session(trace=trace) as sftp:
                    transport = sftp.get_channel().get_transport() if hasattr(sftp, "get_channel") else None
                    used_ssh = False
                    if transport is not None:
                        try:
                            cmd = (
                                f'for f in {BOOKS}/*/nbk; do '
                                '[ -f "$f" ] && stat -c "%Y %s %n" "$f"; '
                                'done | sort -rn'
                            )
                            with transport.open_session(timeout=8) as ch:
                                ch.settimeout(8)
                                ch.exec_command(cmd)
                                chunks = []
                                while True:
                                    data = ch.recv(8192)
                                    if not data:
                                        break
                                    chunks.append(data)
                                out = b"".join(chunks).decode("utf-8", "replace")
                                rc = ch.recv_exit_status()
                            if rc == 0 and out.strip():
                                used_ssh = True
                                prefix = BOOKS.rstrip("/") + "/"
                                for line in out.splitlines():
                                    parts = line.strip().split(" ", 2)
                                    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                                        continue
                                    path = parts[2]
                                    if not path.startswith(prefix) or not path.endswith("/nbk"):
                                        continue
                                    name = path[len(prefix):-4]
                                    kind = kind_of(name)
                                    if kind == "system" or (kind == "book_margin" and not include_book_margins):
                                        continue
                                    rows.append((int(parts[0]), int(parts[1]), name, kind))
                        except Exception:
                            rows = []
                            used_ssh = False

                    if not used_ssh:
                        for name in sftp.listdir(BOOKS):
                            kind = kind_of(name)
                            if kind == "system" or (kind == "book_margin" and not include_book_margins):
                                continue
                            try:
                                st = sftp.lstat(f"{BOOKS}/{name}/nbk")
                            except Exception:
                                continue
                            if stat.S_ISREG(st.st_mode):
                                rows.append((int(st.st_mtime or 0), int(st.st_size or 0), name, kind))
                        rows.sort(key=lambda r: r[0], reverse=True)

                    top = rows[:limit]
                    # For any unresolved top entries, query cc.db read-only on the device in one tiny SQLite call.
                    unresolved_keys = {}
                    for _, _, name, _ in top:
                        t, loc = self._lookup_title_and_location(name, titles, records)
                        if not t:
                            for cand in alias_keys(name):
                                cleaned = cand.lstrip("*")
                                if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", cleaned):
                                    unresolved_keys.setdefault(cleaned, name)
                                    unresolved_keys.setdefault("*" + cleaned, name)
                    live_meta = {}
                    if unresolved_keys and transport is not None:
                        try:
                            in_list = ",".join(f"'{k}'" for k in sorted(unresolved_keys))
                            sql = (
                                "SELECT COALESCE(p_cdeKey,''), COALESCE(p_uuid,''), "
                                "COALESCE(p_titles_0_nominal,''), COALESCE(p_location,'') "
                                f"FROM Entries WHERE p_cdeKey IN ({in_list}) OR p_uuid IN ({in_list});"
                            )
                            cmd = f"sqlite3 -separator '|' {shlex.quote(CCDB)} {shlex.quote(sql)}"
                            with transport.open_session(timeout=5) as ch:
                                ch.settimeout(5)
                                ch.exec_command(cmd)
                                out = ch.recv(16384).decode("utf-8", "replace")
                                if ch.recv_exit_status() == 0:
                                    for line in out.splitlines():
                                        cols = line.split("|")
                                        if len(cols) >= 4:
                                            cde, uid, title_val, loc_val = cols[:4]
                                            for k in (cde, uid):
                                                if k in unresolved_keys:
                                                    live_meta[unresolved_keys[k]] = (title_val.strip(), loc_val.strip())
                        except Exception:
                            pass
            except Exception as exc:
                return dict(
                    ok=False,
                    error="Could not query recent notebooks. Wake the Scribe and retry.",
                    reason=type(exc).__name__,
                    active_host=None,
                    attempted_hosts=trace["attempted_hosts"],
                    notebooks=[],
                )

            items = []
            for mtime, size, name, kind in top:
                title, source_pdf = self._lookup_title_and_location(name, titles, records)
                if name in live_meta:
                    lt, ll = live_meta[name]
                    title = title or lt or None
                    source_pdf = source_pdf or ll or None
                resolved = bool(title)
                if not title:
                    title = f"Notebook {name[:8]}" if UUID.fullmatch(name) else name
                rendered_dir = self.cache / "rendered" / name
                cached_pages = len(list(rendered_dir.glob("*.png"))) if rendered_dir.is_dir() else 0
                items.append(dict(
                    notebook_id=name,
                    title=title,
                    title_resolved=resolved,
                    kind=kind,
                    nbk_bytes=size,
                    last_modified=timestamp(mtime),
                    cached_pages=cached_pages,
                    source_pdf=source_pdf,
                ))
            return dict(
                ok=True,
                active_host=trace["active_host"],
                count=len(items),
                notebooks=items,
            )

    def pull(self, notebook_id, *, use_snapshot=False):
        """Publish a full set only after transfer and conversion both succeed.
        Accepts standalone notebook UUIDs and PDF/book margin containers (!!PDOC!! / !!EBOK!!)."""
        with self.lock:
            if not valid_notebook_id(notebook_id):
                return {"error": "Expected a standalone notebook UUID or valid book-margin ID"}
            folder = self.cache / "notebooks" / notebook_id
            target = self.cache / "rendered" / notebook_id
            raw = folder / "nbk"
            trace = {"active_host": None, "attempted_hosts": []}
            try:
                scratch = ROOT / "_tmp"
                scratch.mkdir(exist_ok=True)
                with tempfile.TemporaryDirectory(dir=scratch) as temp:
                    stage = Path(temp)
                    if use_snapshot and raw.is_file():
                        source = raw
                        modified = raw.stat().st_mtime
                    else:
                        source = stage / "nbk"
                        remote = BOOKS + "/" + notebook_id + "/nbk"
                        with self.session(trace=trace) as sftp:
                            before = sftp.lstat(remote)
                            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= nbk.MAX_BYTES:
                                raise ValueError("Invalid notebook size or type")
                            sftp.get(remote, str(source))
                            after = sftp.lstat(remote)
                            modified = after.st_mtime
                            if (before.st_size != after.st_size or before.st_mtime != modified
                                    or source.stat().st_size != after.st_size):
                                raise IOError("Notebook changed during transfer")
                    output = stage / "pages"
                    counts = nbk.render(source, output)
                    for image in output.glob("*.png"):
                        os.utime(image, (modified, modified))
                    folder.mkdir(parents=True, exist_ok=True)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    previous = stage / "previous"
                    if target.exists():
                        target.rename(previous)
                    try:
                        output.rename(target)
                    except OSError:
                        if previous.exists():
                            previous.rename(target)
                        raise
                    title, source_pdf = self._lookup_title_and_location(notebook_id)
                    non_empty = [i for i, c in enumerate(counts, 1) if c > 0]
                    result = dict(
                        notebook_id=notebook_id,
                        kind=kind_of(notebook_id),
                        page_count=len(counts),
                        non_empty_pages=non_empty,
                        strokes_per_page=counts,
                        last_modified=timestamp(modified),
                    )
                    if title:
                        result["title"] = title
                    if source_pdf:
                        result["source_pdf"] = source_pdf
                    if trace.get("active_host"):
                        result["active_host"] = trace["active_host"]
                    return result
            except Exception as exc:
                return dict(error="Notebook transfer or conversion failed. Wake the Scribe and retry.",
                            reason=type(exc).__name__, cached_pages=len(self.page_files(folder)))

    def notebooks(self, refresh=False, include_book_margins=False):
        with self.lock:
            result = self.sync() if refresh else self.last_result()
            titles = self.title_map()
            items, margins, hidden = [], 0, 0
            for folder in self.folders():
                kind = kind_of(folder.name)
                if kind == "system":
                    hidden += 1
                    continue
                margins += kind == "book_margin"
                if kind == "book_margin" and not include_book_margins:
                    continue
                files = sorted((p for p in folder.rglob("*") if p.is_file()), key=natural)
                pages = self.page_files(folder)
                title = titles.get(folder.name)
                if not title:
                    for path in files + sorted(folder.parent.glob("*.*"), key=natural):
                        if path.is_file() and path.suffix.lower() in DATABASES | {".json"}:
                            title = metadata_title(path, folder.name)
                            if title:
                                break
                resolved = bool(title)
                if not title:
                    title = f"Notebook {folder.name[:8]}" if UUID.fullmatch(folder.name) else folder.name
                modified = max((p.stat().st_mtime for p in files + pages), default=folder.stat().st_mtime)
                items.append(dict(notebook_id=folder.name, title=title, title_resolved=resolved, kind=kind,
                                  page_count=len(pages), needs_pull=not pages and bool(UUID.fullmatch(folder.name)),
                                  available_png_pages=[
                                      p.relative_to(folder).as_posix() if p.is_relative_to(folder)
                                      else p.relative_to(self.cache).as_posix() for p in pages],
                                  last_modified=timestamp(modified)))
            items.sort(key=lambda i: (i["kind"] != "notebook", i["last_modified"]), reverse=False)
            return dict(notebooks=items, book_margin_count=margins, include_book_margins=include_book_margins,
                        hidden_system_folders=hidden, sync=result)

    def page(self, notebook_id, page=1, include_base64=False, as_image=False, refresh=False):
        with self.lock:
            folder = next((p for p in self.folders() if p.name == notebook_id), None)
            if page < 1:
                return {"error": "Page numbers start at 1"}
            if valid_notebook_id(notebook_id) and (refresh or not folder or not self.page_files(folder)):
                result = self.pull(notebook_id, use_snapshot=not refresh)
                if "error" in result:
                    return result
                folder = self.cache / "notebooks" / notebook_id
            if folder is None:
                return {"error": "Unknown notebook ID"}
            pages = self.page_files(folder)
            if not 1 <= page <= len(pages):
                return dict(error="Page out of range", page_count=len(pages))
            path = pages[page-1]
            if not path.resolve().is_relative_to(self.cache.resolve()):
                return {"error": "Invalid cache path"}
            with path.open("rb") as stream:
                head = stream.read(24)
                if len(head) < 24 or not head.startswith(PNG + b"\x00\x00\x00\rIHDR"):
                    return {"error": "Invalid PNG header"}
                width, height = struct.unpack(">II", head[16:24])
                size = path.stat().st_size
                result = dict(notebook_id=folder.name, title=self.title_map().get(folder.name, folder.name),
                              page=page, page_count=len(pages),
                              source="nbk" if path.parent.parent == self.cache / "rendered" else "snapshot",
                              path=str(path.resolve()), width=width, height=height,
                              bytes=size, mime_type="image/png")
                if include_base64 or as_image:
                    if size <= self.max_png:
                        data = base64.b64encode(head + stream.read()).decode("ascii")
                        if include_base64:
                            result["base64"] = data
                        if as_image:
                            result["image_data"] = data
                    else:
                        result["omitted"] = "Exceeds KINDLE_MAX_PNG_BYTES"
                return result

    def resolve_upload_location(self, notebook_id_or_title, explicit_folder=""):
        with self.lock:
            folders = [f for f in self.folders() if kind_of(f.name) != "system"]
            titles = self.title_map()
            for folder in folders:
                if folder.name not in titles:
                    for key in alias_keys(folder.name)[1:]:
                        if titles.get(key):
                            titles[folder.name] = titles[key]
                            break
                if folder.name not in titles:
                    for file in folder.glob("*.*"):
                        if file.suffix.lower() in DATABASES | {".json"}:
                            title = metadata_title(file, folder.name)
                            if title:
                                titles[folder.name] = title
                                break
                    if UUID.fullmatch(folder.name):
                        titles.setdefault(folder.name, f"Notebook {folder.name[:8]}")
            return locations.resolve(notebook_id_or_title, explicit_folder, locations.read_map(self.cache),
                                     titles, {f.name for f in folders})

    def set_upload_location(self, notebook_id_or_title, remote_folder, collection_name=""):
        with self.lock:
            folder = locations.folder_path(remote_folder)
            resolved = self.resolve_upload_location(notebook_id_or_title)
            records = locations.read_map(self.cache)
            record = records.setdefault(resolved["notebook_id"], {})
            record.setdefault("title", resolved["title"])
            record.update(custom_folder=folder, remote_folder=folder, timestamp=timestamp(),
                          last_remote_file=resolved["last_remote_file"], version=resolved["version"])
            if collection_name:
                record["collection_name"] = collection_name.strip()
            locations.save_map(self.cache, records)
            return self.resolve_upload_location(resolved["notebook_id"])

    def push_review_pdf(self, notebook_id, page=1, annotations_json="[]", summary="",
                        corrections_json="[]", practice_problems_json="[]", remote_folder="",
                        filename="", overwrite=False, ink_overlay_json="{}"):
        """Use only local cached ink. No file paths are accepted from tool callers.

        ink_overlay_json maps a physical PDF page number to a rendered ink page, e.g. {"2": "ps2hints/0002.png"}.
        Values must be `<folder>/<NNNN>.png` inside cache/pdf_ink (written by nbk.render); nothing else is read."""
        with self.lock:
            dest = self.resolve_upload_location(notebook_id, remote_folder)
            ident, folder = dest["notebook_id"], dest["remote_folder"]
            source = next((f for f in self.folders() if f.name == ident and kind_of(ident) != "system"), None)
            if not source:
                raise ValueError("Unknown notebook. Sync the index first")
            files = self.page_files(source)
            groups = {}
            page_meta = {}
            for mark in review_items(annotations_json):
                number = int(mark.get("page", page))
                group = groups.setdefault(number, [])
                meta = page_meta.setdefault(number, {})
                if mark.get("question"):
                    meta["question"] = mark["question"]
                if "space_after" in mark:
                    meta["space_after"] = bool(mark["space_after"])
                if "annotations" in mark:
                    group.extend(review_items(mark["annotations"]))
                else:
                    group.append(mark)
            if not groups:
                groups[page] = []
            entries = []
            for number, marks in groups.items():
                if not 1 <= number <= len(files):
                    raise ValueError(f"Page {number} unavailable. Pull the notebook first")
                path = files[number-1].resolve()
                if not path.is_relative_to(self.cache.resolve()):
                    raise ValueError("Invalid cached image path")
                entries.append(dict(page=number, png_path=path, annotations=marks, **page_meta.get(number, {})))
            overlays = {}
            raw = json.loads(ink_overlay_json) if isinstance(ink_overlay_json, str) else (ink_overlay_json or {})
            if not isinstance(raw, dict):
                raise ValueError("ink_overlay_json must map page numbers to ink pages")
            ink_root = (self.cache / "pdf_ink").resolve()
            for key, name in raw.items():
                if not re.fullmatch(r"[\w.-]{1,80}/\d{4}\.png", str(name)):
                    raise ValueError("Ink overlay must look like folder/0001.png")
                ink = (ink_root / str(name)).resolve()
                if not ink.is_relative_to(ink_root) or not ink.is_file():
                    raise ValueError(f"Ink page {name} not found in cache/pdf_ink")
                overlays[int(key)] = ink
            pdf, count = build_review_pdf(ident, dest["title"], entries, summary,
                                          review_items(corrections_json), review_items(practice_problems_json),
                                          overlays)
            base = f"{locations.safe_name(dest['title'])}_p{entries[0]['page']}_Graded"
            if filename:
                if (locations.INVALID.search(filename) or filename.startswith(".") or
                        filename.endswith((" ", ".")) or len(filename.encode()) > 230):
                    raise ValueError("Use a single safe PDF filename")
                base = re.sub(r"(?i)\.pdf$", "", filename)
            version = max(1, dest["version"] + (0 if overwrite else 1))
            use_exact_name = bool(filename)

            def target():
                suffix = "" if use_exact_name else f"_v{version}"
                return f"{folder}/{base}{suffix}.pdf"

            trace = {}
            result = dict(ok=False, page_count=count, active_host=None, remote_path=target(),
                          bytes_written=0, remembered_folder=folder, version=version)
            try:
                with self.session(trace=trace) as sftp:
                    result["active_host"] = trace.get("active_host")
                    mkdir_p(sftp, folder)
                    for _ in range(1000):
                        remote = target()
                        existing = remote_info(sftp, remote)
                        if existing is None or overwrite:
                            break
                        if not use_exact_name or version == 1:
                            version += 1
                        use_exact_name = False
                    else:
                        raise ValueError("No free review filename")
                    result.update(remote_path=remote, version=version)
                    if existing is not None and not stat.S_ISREG(existing.st_mode):
                        raise ValueError("Refusing to replace a non-regular file")
                    if remote.casefold() == dest.get("p_location", "").casefold():
                        raise ValueError("Refusing to overwrite the source document")
                    upload_verified(sftp, remote, pdf, existing is not None)
                    scanned = False
                    try:
                        transport = sftp.get_channel().get_transport()
                        with transport.open_session(timeout=5) as channel:
                            channel.settimeout(5)
                            scan_cmd = (
                                f"lipc-set-prop com.lab126.scanner reScanFile {shlex.quote(remote)} "
                                "|| lipc-set-prop com.lab126.scanner scan /mnt/us/documents"
                            )
                            channel.exec_command(scan_cmd)
                            channel.recv(1024)
                            scanned = channel.recv_exit_status() == 0
                    except Exception:
                        pass  # Firmware scanner support varies. The verified upload stands.
                    result["scanned"] = scanned
            except (OSError, paramiko.SSHException, EOFError) as exc:
                security_failure = isinstance(exc, (paramiko.AuthenticationException, paramiko.BadHostKeyException))
                if trace.get("active_host") or security_failure or "fingerprint" in str(exc).lower():
                    return dict(result, status="upload_failed", error=type(exc).__name__)
                outbox = self.cache / "outbox"
                outbox.mkdir(exist_ok=True)
                local = outbox / (uuid4().hex + ".pdf")
                local.write_bytes(pdf)
                result.update(status="offline", queued=True, local_path=str(local),
                              message="Scribe unreachable. Saved locally for manual retry.")
                local.with_suffix(".json").write_text(json.dumps(dict(result, notebook_id=ident), indent=2), "utf-8")
                return result
            records = locations.read_map(self.cache)
            record = records.setdefault(ident, {})
            now = timestamp()
            history = list(dest["history"])
            history.append(dict(remote_path=remote, timestamp=now, version=version, bytes_written=len(pdf)))
            record.update(last_upload_folder=folder, remote_folder=folder, last_remote_file=remote,
                          timestamp=now, version=version, history=history)
            locations.save_map(self.cache, records)
            return dict(result, ok=True, status="uploaded", bytes_written=len(pdf))


    def clippings(self):
        path = self.cache / LOCAL
        return parse_clippings(path.read_text("utf-8-sig", errors="replace")) if path.exists() else []

    def search(self, query="", book="", limit=20):
        with self.lock:
            matches = [c for c in self.clippings()
                       if book.casefold() in c["title"].casefold()
                       and query.casefold() in " ".join(c.values()).casefold()]
            return dict(total=len(matches), results=matches[:max(0, min(limit, 200))])


def _publish_config(path, staged, backup):
    """Keep the target security descriptor when promoting a private temporary file."""
    if backup is not None and os.name == "nt":
        import ctypes
        from ctypes import wintypes
        replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                            wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID)
        replace.restype = wintypes.BOOL
        # Flags zero: fail rather than ignoring an error merging the target ACL.
        if not replace(str(path), str(staged), str(backup), 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        if os.name != "nt":
            staged.chmod(0o600)
        if backup is not None:
            os.link(path, backup)
        staged.replace(path)


def set_tailscale_ip(address, home_host="192.168.1.14:2022", *, env_path=None):
    """Change only endpoint settings. Do not load credentials through settings()."""
    target = ipaddress.IPv4Address(address)
    if target.is_multicast or target.is_unspecified or target.is_loopback or target.is_link_local or target.is_reserved:
        raise ValueError("Expected a routable Kindle IPv4 address")
    host, sep, raw_port = home_host.partition(":")
    port = int(raw_port) if sep else 2022
    host, port = validate_host_port(host, port)
    hosts = f"{host}:{port},{target}:2022"
    path = Path(env_path) if env_path is not None else ROOT / ".env"
    if path.is_symlink():
        raise ValueError("Refusing to replace a symlink")
    keys = {b"KINDLE_HOSTS": hosts.encode("ascii"), b"KINDLE_HOME_CONNECT_TIMEOUT": b"3",
            b"KINDLE_REMOTE_CONNECT_TIMEOUT": b"12"}
    pattern = re.compile(rb"^[ \t]*(?:export[ \t]+)?['\"]?(" + b"|".join(keys) + rb")['\"]?[ \t]*=")
    current = path.read_bytes() if path.exists() else b""
    bom = b"\xef\xbb\xbf" if current.startswith(b"\xef\xbb\xbf") else b""
    newline = b"\r\n" if b"\r\n" in current else b"\n"
    updated = bytearray(bom)
    found = set()
    for line in current[len(bom):].splitlines(keepends=True):
        match = pattern.match(line)
        if match:
            key = match[1]
            found.add(key)
            if key == b"KINDLE_HOSTS":
                end = line[len(line.rstrip(b"\r\n")):]
                line = key + b"=" + keys[key] + end
        updated.extend(line)
    for key, value in keys.items():
        if key not in found:
            if len(updated) > len(bom) and not updated.endswith(b"\n"):
                updated.extend(newline)
            updated.extend(key + b"=" + value + newline)
    backup = None
    if path.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(path.name + ".bak." + stamp)
        if backup.exists():
            raise FileExistsError("Backup already exists")
    scratch = ROOT / "_tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        staged = Path(temp) / "endpoints"
        staged.write_bytes(updated)
        if path.exists() != (backup is not None) or (backup and path.read_bytes() != current):
            raise RuntimeError("Configuration changed concurrently")
        _publish_config(path, staged, backup)
    return hosts, backup


def main(argv=None, *, env_path=None):
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--probe", action="store_true")
    action.add_argument("--set-tailscale-ip", metavar="IPv4", help="Configure direct Kindle failover on TCP 2022")
    parser.add_argument("--home-host", metavar="HOST:PORT", help="LAN endpoint (default 192.168.1.14:2022)")
    args = parser.parse_args(argv)
    if args.set_tailscale_ip is not None:
        try:
            hosts, backup = set_tailscale_ip(args.set_tailscale_ip, args.home_host or "192.168.1.14:2022",
                                             env_path=env_path)
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(f"Cannot configure endpoints ({type(exc).__name__}). Check IPv4, home host and file access.")
        print("Direct failover configured:", hosts)
        if backup:
            print("Backup:", backup.name)
        return
    if args.home_host:
        parser.error("--home-host requires --set-tailscale-ip")
    try:
        Scribe().probe()
    except Exception as exc:
        parser.exit(1, f"Probe failed ({type(exc).__name__}). Check .env, host key, SFTP and device wake state.\n")


if __name__ == "__main__":
    main()
