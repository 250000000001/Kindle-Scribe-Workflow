import argparse
import asyncio
import base64
import json
import secrets
import socket
import socketserver
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from starlette.testclient import TestClient

import dns_shield as dns
import scribe_client as sc
import pdf_review_builder as builder
with patch.object(sc, "settings", return_value={}):
    import server

LOOP = ("127.0.0.1", 0)
ANSWER = struct.pack("!HHHIH4s", 0xc00c, 1, 1, 30, 4, socket.inet_aton("192.0.2.1"))


def query(name):
    labels = b"".join(bytes([len(x)]) + x.encode() for x in name.split("."))
    return dns.HEADER.pack(123, 256, 1, 0, 0, 0) + labels + b"\0\0\1\0\1"


class Upstream(socketserver.BaseRequestHandler):
    def handle(self):
        packet, sock = self.request
        self.server.seen.append(packet)
        reply = dns.HEADER.pack(123, 0x8180, 1, 1, 0, 0) + packet[12:] + ANSWER
        sock.sendto(reply, self.client_address)


class DNS(unittest.TestCase):
    def setUp(self):
        self.up = socketserver.UDPServer(LOOP, Upstream)
        self.up.seen = []
        self.proxy = dns.Shield(LOOP, self.up.server_address, ["example.org"])
        for svc in (self.up, self.proxy):
            thread = threading.Thread(target=svc.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            self.addCleanup(svc.server_close)
            self.addCleanup(svc.shutdown)

    def ask(self, packet):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(3)
            sock.sendto(packet, self.proxy.server_address)
            return sock.recv(4096)

    def test_forward(self):
        for name in ("kindlemodding.org", "sub.github.com", "RAW.GitHubusercontent.com", "example.org"):
            packet = query(name)
            self.assertEqual(self.ask(packet), dns.HEADER.pack(123, 0x8180, 1, 1, 0, 0) + packet[12:] + ANSWER)
            self.assertEqual(self.up.seen[-1], packet)

    def test_nxdomain(self):
        for name in ("softwareupdates.amazon.com", "d1s31zyz7dcc2d.cloudfront.net", "badgithub.com"):
            packet = query(name)
            reply = self.ask(packet)
            self.assertEqual(dns.HEADER.unpack_from(reply), (123, 0x8183, 1, 0, 0, 0))
            self.assertEqual(reply[12:], packet[12:])
        self.assertFalse(self.up.seen)

    def test_invalid(self):
        for tail in (b"\xc0\x0c", b"\x07github", b"\x40" + b"a" * 64):
            self.assertEqual(self.ask(query("github.com")[:12] + tail)[3] & 15, 1)
        self.assertFalse(self.up.seen)
        with self.assertRaises(argparse.ArgumentTypeError):
            dns.extra_domain("amazon.com")


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
CLIPPINGS = b"""A Book (A. Writer)
- Your Highlight on page 9 | Location 33-34 | Added on Tuesday

Blue sky
==========
Other (B)
- Your Note at Location 21 | Added on Friday

Line one
Line two
==========
"""


def make_ccdb():
    with tempfile.TemporaryDirectory(dir=ROOT_DIR / "_tmp") as d:
        path = Path(d) / "cc.db"
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE Entries(p_uuid, p_cdeKey, p_cdeType, p_titles_0_nominal);"
                         "INSERT INTO Entries VALUES('u-1','B004UJ05HU','EBOK','Critique of Pure Reason');"
                         "INSERT INTO Entries VALUES('u-2','ABC123','PDOC','My Paper');")
        db.commit()
        db.close()
        return path.read_bytes()


UUID_NB = "2580ad15-c09c-4c47-9f9b-edaaf2738497"


class Bridge(unittest.TestCase):
    def setUp(self):
        scratch = sc.ROOT / "_tmp"
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)
        with patch.object(sc, "settings", return_value={"KINDLE_HOST": LOOP[0],
                                                        "KINDLE_PASSWORD": secrets.token_hex()}):
            self.client = sc.Scribe(self.cache)
        self.enterContext(patch.object(server, "client", self.client))
        self.enterContext(patch.object(server, "settings", return_value=self.client.config))
        ssh = self.enterContext(patch.object(sc.paramiko, "SSHClient"))
        self.ssh = ssh.return_value.__enter__.return_value
        self.sftp = self.ssh.open_sftp.return_value.__enter__.return_value
        self.files = {sc.CLIPS: CLIPPINGS, sc.BOOKS + "/id/metadata.json": b'{"title":"Travel"}',
                      sc.BOOKS + "/id/thumbnails/10.png": PNG, sc.BOOKS + "/id/thumbnails/2.png": PNG,
                      sc.BOOKS + "/id/source.nbk": b"notes", sc.CCDB: make_ccdb(),
                      sc.BOOKS + "/B004UJ05HU!!EBOK!!notebook/x.json": b"{}",
                      sc.BOOKS + "/ABC123!!PDOC!!notebook/x.json": b"{}",
                      sc.BOOKS + f"/{UUID_NB}/nbk": b"x",
                      sc.BOOKS + f"/thumbnails/{UUID_NB}.png": PNG,
                      sc.BOOKS + "/page_cache/x.json": b"{}"}
        self.sftp.listdir_attr.side_effect = self.listing
        self.sftp.get.side_effect = self.get

    def get(self, remote, dest):
        Path(dest).write_bytes(self.files[remote])

    def listing(self, root):
        entries = {}
        for path, data in self.files.items():
            if path.startswith(root + "/"):
                name, slash, _ = path[len(root)+1:].partition("/")
                entries[name] = SimpleNamespace(filename=name, st_size=len(data), st_mtime=1234567890,
                                                st_mode=stat.S_IFDIR if slash else stat.S_IFREG)
        return list(entries.values())

    def test_sync_pages(self):
        result = server.sync_scribe_snapshot()
        self.assertEqual(result["files"]["png"], 3)
        self.assertEqual((self.cache / sc.LOCAL).read_bytes(), CLIPPINGS)
        self.assertFalse((self.cache / "notebooks/id/source.nbk").exists())
        book = next(b for b in server.list_scribe_notebooks()["notebooks"] if b["notebook_id"] == "id")
        self.assertEqual((book["title"], book["page_count"]), ("Travel", 2))
        page = self.client.page("id")
        self.assertTrue(page["path"].endswith("2.png"))
        self.assertEqual((page["width"], page["height"], page["bytes"]), (1, 1, len(PNG)))
        self.assertNotIn("base64", page)
        second = self.client.page("id", 2, True)
        self.assertEqual(base64.b64decode(second["base64"]), PNG)
        self.client.max_png = 0
        self.assertIn("omitted", self.client.page("id", 1, True))
        for number in (0, 3):
            self.assertIn("error", self.client.page("id", number))
        self.assertIn("error", self.client.page(".."))
        self.assertEqual(server.sync_scribe_snapshot(True)["files"]["nbk"], 2)
        self.assertEqual(server.get_scribe_status()["notebook_count"], 6)

    def test_offline(self):
        before = self.client.sync()
        self.ssh.connect.side_effect = TimeoutError()
        after = server.list_scribe_notebooks(True)
        self.assertFalse(after["sync"]["reachable"])
        self.assertEqual(before["last_sync"], after["sync"]["last_sync"])
        self.assertEqual(next(b for b in after["notebooks"] if b["notebook_id"] == "id")["page_count"], 2)
        self.assertEqual(server.get_scribe_status()["clipping_count"], 2)
        self.assertNotIn(self.client.config["KINDLE_PASSWORD"], str(server.get_scribe_status()))

    def test_interrupted(self):
        self.client.sync()
        self.files[sc.CLIPS] = b"changed"
        self.sftp.listdir_attr.side_effect = EOFError()
        self.assertFalse(self.client.sync()["reachable"])
        self.assertEqual((self.cache / sc.LOCAL).read_bytes(), CLIPPINGS)
        self.assertTrue(Path(self.client.page("id")["path"]).exists())

    def test_title_map_and_margins(self):
        self.client.sync()
        titles = json.loads((self.cache / "title_map.json").read_text("utf-8"))
        self.assertEqual(titles["B004UJ05HU!!EBOK!!notebook"], "Critique of Pure Reason")
        self.assertEqual(titles["ABC123"], "My Paper")
        default = server.list_scribe_notebooks()
        self.assertEqual(default["book_margin_count"], 2)
        self.assertEqual(default["hidden_system_folders"], 2)
        self.assertEqual({n["kind"] for n in default["notebooks"]}, {"notebook"})
        self.assertEqual(default["notebooks"][0]["kind"], "notebook")
        full = server.list_scribe_notebooks(include_book_margins=True)
        margins = {n["notebook_id"]: n for n in full["notebooks"] if n["kind"] == "book_margin"}
        self.assertEqual(len(margins), 2)
        self.assertEqual(margins["B004UJ05HU!!EBOK!!notebook"]["title"], "Critique of Pure Reason")
        self.assertEqual([n["kind"] for n in full["notebooks"]][-2:], ["book_margin"] * 2)
        uuid_nb = next(n for n in default["notebooks"] if n["notebook_id"] == UUID_NB)
        self.assertEqual((uuid_nb["title"], uuid_nb["page_count"], uuid_nb["title_resolved"]),
                         ("Notebook 2580ad15", 0, False))

    def test_cc_db_missing_keeps_sync(self):
        del self.files[sc.CCDB]
        self.sftp.get.side_effect = lambda r, d: (_ for _ in ()).throw(FileNotFoundError()) if r == sc.CCDB else self.get(r, d)
        self.assertTrue(self.client.sync()["reachable"])

    def test_coordinates(self):
        blob = bytes.fromhex("010104000000215d 000104")
        self.assertEqual(list(sc.nbk.coordinates(blob, 4)), [256, 260, 265, 269])
        with self.assertRaises(ValueError):
            list(sc.nbk.coordinates(blob[:-1], 4))

    def test_cover_is_not_a_page(self):
        self.client.sync()
        self.ssh.connect.side_effect = TimeoutError()
        blocks = server.read_scribe_notebook_page(UUID_NB)
        self.assertEqual(len(blocks), 1)
        self.assertIn("error", json.loads(blocks[0].text))
        self.assertIn("error", server.pull_scribe_notebook("../invalid"))

    def test_image_content(self):
        def fake_render(source, output):
            self.assertEqual(source.read_bytes(), b"x")
            output.mkdir()
            for name in ("0001.png", "0002.png"):
                (output / name).write_bytes(PNG)
            return [3, 4]
        self.sftp.lstat.return_value = SimpleNamespace(st_size=1, st_mode=stat.S_IFREG, st_mtime=1234567890)
        self.enterContext(patch.object(sc.nbk, "render", side_effect=fake_render))
        self.client.sync()
        blocks = server.read_scribe_notebook_page(UUID_NB)
        self.assertEqual([b.type for b in blocks], ["text", "image"])
        self.assertEqual(base64.b64decode(blocks[1].data), PNG)
        self.assertEqual(json.loads(blocks[0].text)["page"], 1)
        self.assertNotIn("base64", blocks[0].text)
        self.assertEqual(json.loads(blocks[0].text)["page_count"], 2)
        self.ssh.connect.side_effect = TimeoutError()
        self.assertIn("error", self.client.page(UUID_NB, refresh=True))
        self.assertEqual(self.client.page(UUID_NB, 2)["source"], "nbk")
        self.assertEqual(len(server.read_scribe_notebook_page(UUID_NB, as_image=False)), 1)
        self.client.max_png = 0
        self.assertIn("omitted", server.read_scribe_notebook_page(UUID_NB)[0].text)

    def test_search(self):
        self.client.sync()
        found = server.search_scribe_clippings("SKY", "book")["results"]
        self.assertEqual(found, [dict(title="A Book", author="A. Writer", type="highlight",
                                      page="9", location="33-34", date="Tuesday", text="Blue sky")])
        self.assertEqual(server.search_scribe_clippings(book="OTHER")["results"][0]["text"], "Line one\nLine two")
        self.assertEqual(len(self.client.search(limit=1)["results"]), 1)

    def test_probe_with_key(self):
        self.client.config.pop("KINDLE_PASSWORD")
        self.client.config["KINDLE_KEY_PATH"] = "test-key"
        with patch("builtins.print") as output:
            self.client.probe()
        options = self.ssh.connect.call_args.kwargs
        self.assertEqual(options["port"], 2022)
        self.assertEqual(options["key_filename"], str(sc.ROOT / "test-key"))
        self.assertIsNone(options["password"])
        self.assertFalse(options["allow_agent"] or options["look_for_keys"])
        self.assertIn("id/thumbnails/10.png", str(output.call_args_list))
        self.sftp.get.assert_not_called()

    def test_reject_remote_traversal(self):
        self.sftp.listdir_attr.side_effect = None
        self.sftp.listdir_attr.return_value = [SimpleNamespace(filename="..", st_mode=stat.S_IFDIR)]
        self.assertEqual(self.client.sync()["error"], "ValueError")
        self.assertFalse((self.cache / sc.LOCAL).exists())

    def test_reload_device(self):
        new = dict(self.client.config, KINDLE_HOST="127.0.0.2")
        with patch.object(server, "settings", return_value=new), patch.object(sc, "settings", return_value=new):
            self.assertEqual(server.get_scribe_status()["host"], "127.0.0.2")
            self.ssh.connect.assert_not_called()

    def test_database(self):
        folder = self.cache / "notebooks/id"
        folder.mkdir(parents=True)
        self.assertEqual(self.client.notebooks()["notebooks"][0]["title"], "id")
        db = sqlite3.connect(folder / "metadata.db")
        db.executescript("CREATE TABLE books(id, title); INSERT INTO books VALUES('id','Diary');")
        db.close()
        self.assertEqual(self.client.notebooks()["notebooks"][0]["title"], "Diary")

    def test_app(self):
        names = {t.name for t in asyncio.run(server.mcp.list_tools())}
        self.assertEqual(names, {"get_scribe_upload_location", "set_scribe_upload_location",
                                 "push_scribe_review_pdf", "pull_scribe_notebook", "list_recent_scribe_work",
                                 "get_scribe_status", "sync_scribe_snapshot", "list_scribe_notebooks",
                                 "read_scribe_notebook_page", "search_scribe_clippings"})
        app = server.mcp.streamable_http_app(transport_security=server.security)
        with TestClient(app, base_url=f"http://host.docker.internal:{server.PORT}") as http:
            response = http.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                                 json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                       "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                                  "clientInfo": {"name": "test", "version": "1"}}})
            self.assertEqual(response.status_code, 200)
            self.assertIn("serverInfo", response.text)
        self.ssh.connect.assert_not_called()

    def test_host_headers(self):
        app = server.mcp.streamable_http_app(transport_security=server.security)
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "t", "version": "1"}}}
        with TestClient(app) as http:
            for host, code in (("host.docker.internal:8111", 200), ("127.0.0.1:8111", 200),
                               ("localhost:9999", 200), ("evil.example:8111", 421)):
                r = http.post("/mcp", headers={"Host": host, "Accept": "application/json, text/event-stream"}, json=body)
                self.assertEqual(r.status_code, code, host)

    def test_multi_host_failover_and_timeouts(self):
        secret_pw = secrets.token_hex(16)
        cfg = {
            "KINDLE_HOSTS": "192.168.1.14:2022,100.64.10.20:22022",
            "KINDLE_HOME_CONNECT_TIMEOUT": "3",
            "KINDLE_REMOTE_CONNECT_TIMEOUT": "12",
            "KINDLE_PASSWORD": secret_pw,
        }
        self.client.apply_config(cfg)
        self.enterContext(patch.object(server, "settings", return_value=cfg))

        seen_calls = []

        def fake_connect(host, **kwargs):
            seen_calls.append((host, kwargs["port"], kwargs["timeout"]))
            if host == "192.168.1.14":
                raise TimeoutError(f"timed out talking to {host} with {secret_pw}")

        self.ssh.connect.side_effect = fake_connect
        report = server.sync_scribe_snapshot()
        self.assertTrue(report["reachable"])
        self.assertEqual(report["active_host"], "100.64.10.20:22022")
        self.assertEqual(seen_calls, [("192.168.1.14", 2022, 3.0), ("100.64.10.20", 22022, 12.0)])
        self.assertEqual(len(report["attempted_hosts"]), 2)
        self.assertFalse(report["attempted_hosts"][0]["ok"])
        self.assertEqual(report["attempted_hosts"][0]["endpoint"], "192.168.1.14:2022")
        self.assertIn("TimeoutError", report["attempted_hosts"][0]["error"])
        self.assertTrue(report["attempted_hosts"][1]["ok"])
        self.assertEqual(report["attempted_hosts"][1]["endpoint"], "100.64.10.20:22022")

        status = server.get_scribe_status()
        self.assertEqual(status["active_host"], "100.64.10.20:22022")
        self.assertEqual(status["hosts"], ["192.168.1.14:2022", "100.64.10.20:22022"])
        self.assertEqual(len(status["attempted_hosts"]), 2)
        status_json = (self.cache / "sync_status.json").read_text("utf-8")
        self.assertNotIn(secret_pw, status_json)
        self.assertNotIn(secret_pw, str(status))

    def test_backward_compat_single_host(self):
        cfg = {
            "KINDLE_HOST": "192.168.1.55",
            "KINDLE_PORT": "2022",
            "KINDLE_HOSTS": "",
            "KINDLE_CONNECT_TIMEOUT": "7",
            "KINDLE_PASSWORD": secrets.token_hex(8),
        }
        self.client.apply_config(cfg)
        self.enterContext(patch.object(server, "settings", return_value=cfg))
        report = server.sync_scribe_snapshot()
        self.assertTrue(report["reachable"])
        self.assertEqual(report["active_host"], "192.168.1.55:2022")
        args = self.ssh.connect.call_args
        self.assertEqual(args.args[0], "192.168.1.55")
        self.assertEqual(args.kwargs["port"], 2022)
        self.assertEqual(args.kwargs["timeout"], 7.0)
        status = server.get_scribe_status()
        self.assertEqual((status["host"], status["port"]), ("192.168.1.55", 2022))

    def test_pinned_ssh_fingerprint_policy_accepts_and_rejects(self):
        kindle_key = sc.paramiko.ECDSAKey.generate()
        other_key = sc.paramiko.ECDSAKey.generate()
        kindle_fp = sc.key_fingerprint(kindle_key)
        other_fp = sc.key_fingerprint(other_key)
        self.assertNotEqual(kindle_fp, other_fp)

        # 1) Explicit KINDLE_SSH_HOST_FINGERPRINT accepts failover host with matching key
        dummy_client = sc.paramiko.SSHClient()
        policy = sc.PinnedFingerprintPolicy({kindle_fp})
        policy.missing_host_key(dummy_client, "[100.64.10.20]:22022", kindle_key)
        self.assertIsNotNone(dummy_client.get_host_keys().lookup("[100.64.10.20]:22022"))

        # 2) Mismatched key raises clear SSHException with presented vs expected fingerprint
        with self.assertRaises(sc.paramiko.SSHException) as ctx:
            policy.missing_host_key(dummy_client, "[100.64.10.20]:22022", other_key)
        self.assertIn(other_fp, str(ctx.exception))
        self.assertIn(kindle_fp, str(ctx.exception))

        # 3) Empty trusted set rejects (never auto-adds)
        empty_policy = sc.PinnedFingerprintPolicy(set(), allow_confirm_if_empty=False)
        with self.assertRaises(sc.paramiko.SSHException):
            empty_policy.missing_host_key(dummy_client, "[100.64.10.20]:22022", kindle_key)

        # 4) Fallback matching against already-trusted keys stored in cache/known_hosts
        known_path = self.cache / "known_hosts"
        hk = sc.paramiko.HostKeys()
        hk.add("[192.168.1.14]:2022", kindle_key.get_name(), kindle_key)
        hk.save(str(known_path))
        self.client.apply_config({
            "KINDLE_HOSTS": "192.168.1.14:2022,100.64.10.20:22022",
            "KINDLE_PASSWORD": secrets.token_hex(8),
        })
        trusted = self.client.trusted_fingerprints(known_path)
        self.assertEqual(trusted, {kindle_fp})
        fallback_policy = sc.PinnedFingerprintPolicy(trusted)
        fallback_client = sc.paramiko.SSHClient()
        fallback_policy.missing_host_key(fallback_client, "[100.64.10.20]:22022", kindle_key)
        with self.assertRaises(sc.paramiko.SSHException):
            fallback_policy.missing_host_key(fallback_client, "[100.64.10.20]:22022", other_key)

    def test_full_offline_failover_preserves_cache_and_title_map(self):
        before = self.client.sync()
        self.assertTrue(before["reachable"])
        titles_before = (self.cache / "title_map.json").read_text("utf-8")

        cfg = {
            "KINDLE_HOSTS": "192.168.1.14:2022,100.64.10.20:22022",
            "KINDLE_PASSWORD": secrets.token_hex(12),
        }
        self.client.apply_config(cfg)
        self.enterContext(patch.object(server, "settings", return_value=cfg))

        def all_fail(host, **kwargs):
            if host == "192.168.1.14":
                raise TimeoutError("home unreachable")
            raise ConnectionRefusedError("relay offline")

        self.ssh.connect.side_effect = all_fail
        after = server.sync_scribe_snapshot()
        self.assertFalse(after["reachable"])
        self.assertIsNone(after["active_host"])
        self.assertEqual(after["last_sync"], before["last_sync"])
        self.assertEqual(len(after["attempted_hosts"]), 2)
        self.assertEqual(
            [a["endpoint"] for a in after["attempted_hosts"]],
            ["192.168.1.14:2022", "100.64.10.20:22022"],
        )
        # Existing cache & title_map.json remain intact
        self.assertEqual((self.cache / sc.LOCAL).read_bytes(), CLIPPINGS)
        self.assertEqual((self.cache / "title_map.json").read_text("utf-8"), titles_before)
        self.assertEqual(next(b for b in server.list_scribe_notebooks()["notebooks"] if b["notebook_id"] == "id")["page_count"], 2)
    def test_discover_and_retain_pin(self):
        db = sqlite3.connect(":memory:")
        db.deserialize(self.files[sc.CCDB])
        db.executescript("""
            ALTER TABLE Entries ADD COLUMN p_location;
            UPDATE Entries SET p_location='/mnt/us/documents/Study/Algebra/My Paper.pdf' WHERE p_uuid='u-2';
            CREATE TABLE Collections(p_entry_uuid, p_collection_uuid);
            INSERT INTO Entries VALUES('group',NULL,'COLL','Revision / Theory',NULL);
        """)
        db.execute("INSERT INTO Entries VALUES(?,NULL,'NOTE','Workbook',NULL)", (UUID_NB,))
        db.execute("INSERT INTO Collections VALUES(?, 'group')", (UUID_NB,))
        db.commit()
        self.files[sc.CCDB] = db.serialize()
        db.close()
        self.assertTrue(self.client.sync()["reachable"])
        get = server.get_scribe_upload_location
        self.assertEqual(get("My Paper")["remote_folder"], "/mnt/us/documents/Study/Algebra")
        self.assertEqual(get("ABC123!!PDOC!!notebook")["source"], "source_doc_folder")
        self.assertEqual(get(UUID_NB)["source"], "cc_db_collection")
        self.assertEqual(get(UUID_NB)["remote_folder"], "/mnt/us/documents/Revision _ Theory")
        server.set_scribe_upload_location("Workbook", "Custom/Week 1")
        self.client.sync()
        saved = json.loads((self.cache / "location_map.json").read_text("utf-8"))
        self.assertEqual(saved[UUID_NB]["custom_folder"], "/mnt/us/documents/Custom/Week 1")
        self.assertEqual(saved[UUID_NB]["collections"], ["Revision / Theory"])
        self.assertEqual(get(UUID_NB)["source"], "pinned")

    def test_location_reload_and_precedence(self):
        self.client.sync()
        self.assertEqual(server.get_scribe_upload_location(UUID_NB)["source"], "default")
        self.assertEqual(server.get_scribe_upload_location("id")["source"], "notebook_title")
        server.set_scribe_upload_location("Travel", r"Year\Maps/", "Maps")
        with patch.object(sc, "settings", return_value={}):
            client = sc.Scribe(self.cache)
        self.assertEqual(client.resolve_upload_location("id")["remote_folder"], "/mnt/us/documents/Year/Maps")
        self.assertEqual(client.resolve_upload_location("Travel", "Next")["remote_folder"], "/mnt/us/documents/Next")
        for value in ("../etc", "/mnt/us/documents2", "/etc", "a\\..\\root", "C:\\bad", ""):
            with self.assertRaises(ValueError):
                client.set_upload_location("id", value)

    def test_review_layout_and_xref(self):
        png = self.cache / "source.png"
        png.write_bytes(PNG)
        mark = dict(x_pct=.1, y_pct=.2, w_pct=.4, h_pct=.2, label="Sign", severity="Error", comment="Check x.")
        for engine in (builder.Image, None):
            with patch.object(builder, "Image", engine):
                data, pages = builder.build_review_pdf("id", "Algebra",
                    [dict(page=1, png_path=png, annotations=[mark])], "8/10",
                    [dict(problem="Roots", mistake="Sign", fix="Negate", step_by_step=["Expand", "Factor"])],
                    [dict(prompt="Solve x^2 = 4", hint="Factor", workspace_lines=10)])
            self.assertEqual(pages, 4)  # marked page + blank correction page + review + practice
            self.assertTrue(data.startswith(b"%PDF-1.4"))
            for token in (b"/Count 4", b"Your corrections", b"[1]", b"Step 2", b"Practice", b"/Subtype /Image"):
                self.assertIn(token, data)
            xref = int(data.split(b"startxref\n")[-1].splitlines()[0])
            self.assertEqual(data[xref:xref+4], b"xref")
            for i, row in enumerate(data[xref:].splitlines()[3:], 1):
                if row == b"trailer":
                    break
                self.assertTrue(data[int(row[:10]):].startswith(f"{i} 0 obj".encode()))
        with self.assertRaises(ValueError):
            builder.build_review_pdf("id", "", [dict(page=1, png_path=png, annotations=[dict(mark, x_pct=.95)])])

    def test_ink_overlay_is_drawn_as_transparent_layer_on_the_chosen_page(self):
        png = self.cache / "source.png"
        png.write_bytes(PNG)
        mark = dict(x_pct=.1, y_pct=.2, w_pct=.4, h_pct=.2, label="Sign", severity="Error", comment="Check x.")
        entry = dict(page=1, png_path=png, annotations=[mark])
        plain, _ = builder.build_review_pdf("id", "T", [entry])
        data, pages = builder.build_review_pdf("id", "T", [entry], ink_overlays={2: png})
        self.assertEqual(pages, 2)  # marked page + blank page; overlay lands on the blank one
        self.assertNotIn(b"/SMask", plain)
        self.assertEqual(data.count(b"/SMask"), 1)
        self.assertIn(b"/Ov Do", data)
        with self.assertRaises((ValueError, OSError)):
            builder.build_review_pdf("id", "T", [entry], ink_overlays={1: self.cache / "missing.png"})

    def test_blank_correction_page_follows_marked_pages_only(self):
        png = self.cache / "source.png"
        png.write_bytes(PNG)
        mark = dict(x_pct=.1, y_pct=.2, w_pct=.4, h_pct=.2, label="Sign", severity="Error", comment="Check x.")
        _, marked = builder.build_review_pdf("id", "T", [dict(page=1, png_path=png, annotations=[mark])])
        _, unmarked = builder.build_review_pdf("id", "T", [dict(page=1, png_path=png, annotations=[])])
        _, opted_out = builder.build_review_pdf("id", "T", [dict(page=1, png_path=png, annotations=[mark],
                                                                  space_after=False)])
        _, ok_only = builder.build_review_pdf("id", "T", [dict(page=1, png_path=png,
                                                               annotations=[dict(mark, severity="ok")])])
        self.assertEqual((marked, unmarked, opted_out, ok_only), (2, 1, 1, 1))

    def mock_destination(self):
        fs = {"/mnt/us/documents": None}
        def info(path):
            if path not in fs:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_mode=stat.S_IFDIR if fs[path] is None else stat.S_IFREG,
                                   st_size=len(fs[path] or b""))
        def open_file(path, mode):
            self.assertEqual(mode, "wx")
            self.assertNotIn(path, fs)
            stream = unittest.mock.MagicMock()
            stream.__enter__.return_value.write.side_effect = lambda data: fs.update({path: data})
            return stream
        self.sftp.file.side_effect = open_file
        self.sftp.stat.side_effect = self.sftp.lstat.side_effect = info
        self.sftp.mkdir.side_effect = lambda path: fs.update({path: None})
        self.sftp.remove.side_effect = fs.pop
        self.sftp.rename.side_effect = self.sftp.posix_rename.side_effect = lambda a, b: fs.update({b: fs.pop(a)})
        return fs

    def test_push_failover_version_and_overwrite(self):
        self.client.sync()
        from unittest.mock import MagicMock
        fs = self.mock_destination()
        self.client.apply_config(dict(self.client.config, KINDLE_HOSTS="192.168.1.14:2022,100.64.10.20:22022"))
        self.enterContext(patch.object(server, "settings", return_value=self.client.config))
        self.ssh.connect.side_effect = [TimeoutError(), None, None, None]
        self.sftp.get_channel.return_value.get_transport.return_value.open_session.side_effect = OSError()
        result = server.push_scribe_review_pdf("id", remote_folder="Math/Review",
                    annotations_json=[{"page": 1, "annotations": []}, {"page": 2, "annotations": []}],
                    corrections_json={"problem": "A", "step_by_step": ["Check"]},
                    practice_problems_json='[{"prompt":"Try again"}]')
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["active_host"], "100.64.10.20:22022")
        self.assertEqual(result["page_count"], 4)
        self.assertEqual(self.sftp.mkdir.call_count, 2)
        first = "/mnt/us/documents/Math/Review/Travel_p1_Graded_v1.pdf"
        self.assertEqual(result["remote_path"], first)
        self.assertEqual(len(fs[first]), result["bytes_written"])
        second = server.push_scribe_review_pdf("id")
        self.assertEqual(second["remote_path"], first.replace("v1", "v2"))
        third = server.push_scribe_review_pdf("id", overwrite=True, summary="Updated")
        self.assertEqual(third["remote_path"], second["remote_path"])
        self.assertIn(b"Updated", fs[third["remote_path"]])
        saved = server.get_scribe_upload_location("Travel")
        self.assertEqual(saved["last_upload_folder"], "/mnt/us/documents/Math/Review")
        self.assertEqual(len(saved["history"]), 3)

    def test_outbox_and_multiple_page_inputs(self):
        self.client.sync()
        self.ssh.connect.side_effect = TimeoutError()
        result = server.push_scribe_review_pdf("id", filename="Unit.pdf", remote_folder="Study",
                annotations_json={"x_pct":0, "y_pct":0, "w_pct":.2, "h_pct":.2}, summary="Test")
        self.assertFalse(result["ok"])
        self.assertTrue(result["queued"])
        self.assertEqual(result["remote_path"], "/mnt/us/documents/Study/Unit.pdf")
        path = Path(result["local_path"])
        self.assertEqual(path.parent, self.cache / "outbox")
        self.assertTrue(path.read_bytes().startswith(b"%PDF-1.4"))
        self.assertEqual(json.loads(path.with_suffix(".json").read_text())["remote_path"], result["remote_path"])
        self.assertEqual(server.get_scribe_upload_location("id")["version"], 0)

    def test_reject_incomplete_and_unsafe_upload(self):
        self.client.sync()
        from unittest.mock import MagicMock
        fs = self.mock_destination()
        self.sftp.stat.side_effect = lambda path: SimpleNamespace(st_size=0)
        result = server.push_scribe_review_pdf("id")
        self.assertFalse(result["ok"])
        self.assertFalse(any(p.endswith((".pdf", ".part")) for p in fs))
        self.assertEqual(server.get_scribe_upload_location("id")["history"], [])
        for params in (dict(filename="../oops"), dict(page=3), dict(remote_folder="/tmp"),
                       dict(annotations_json="oops")):
            with self.assertRaises(ValueError):
                server.push_scribe_review_pdf("id", **params)
        self.sftp.lstat.side_effect = lambda path: SimpleNamespace(st_mode=stat.S_IFLNK)
        with self.assertRaises(ValueError):
            server.push_scribe_review_pdf("id")




    def test_mcp_structured_review_inputs(self):
        self.client.sync()
        self.mock_destination()
        args = dict(notebook_id="id", annotations_json=[dict(page=1, annotations=[])],
                    corrections_json={"problem": "Check", "step_by_step": "Expand"},
                    practice_problems_json='[{"prompt":"Subtract 4"}]')
        response = asyncio.run(server.mcp.call_tool("push_scribe_review_pdf", args))
        self.assertFalse(response.is_error)
        self.assertEqual(response.structured_content["page_count"], 3)
        self.assertTrue(response.structured_content["ok"])

    def test_filename_collision_and_manual_override(self):
        self.client.sync()
        from unittest.mock import MagicMock
        fs = self.mock_destination()
        fs["/mnt/us/documents/Travel/Custom.pdf"] = b"original"
        first = server.push_scribe_review_pdf("id", filename="Custom.pdf")
        self.assertTrue(first["remote_path"].endswith("Custom_v2.pdf"))
        second = server.push_scribe_review_pdf("id", filename="Next.pdf")
        self.assertTrue(second["remote_path"].endswith("/Next.pdf"))
        self.assertEqual(fs["/mnt/us/documents/Travel/Custom.pdf"], b"original")

    def test_collection_membership_and_title_ambiguity(self):
        db = sqlite3.connect(":memory:")
        db.executescript("""
            CREATE TABLE Entries(p_uuid, p_titles_0_nominal, p_location);
            INSERT INTO Entries VALUES ('id','Diary',NULL);
            INSERT INTO Entries VALUES ('other','Diary','file:///mnt/us/documents/Year%201/Diary.pdf');
            CREATE TABLE Collections(p_uuid,p_collectionName);
            INSERT INTO Collections VALUES('id','Study');
        """)
        self.files[sc.CCDB] = db.serialize()
        db.close()
        self.files[sc.BOOKS + "/other/1.png"] = PNG
        self.client.sync()
        self.assertEqual(server.get_scribe_upload_location("id")["remote_folder"], "/mnt/us/documents/Study")
        self.assertEqual(server.get_scribe_upload_location("other")["remote_folder"], "/mnt/us/documents/Year 1")
        with self.assertRaises(ValueError):
            server.set_scribe_upload_location("Diary", "Unclear")

    def test_long_notes_and_workspace(self):
        png = self.cache / "work.png"
        png.write_bytes(PNG)
        note = dict(x_pct=0, y_pct=0, w_pct=1, h_pct=1, comment="Explain the reasoning. " * 150)
        data, pages = builder.build_review_pdf("id", "Workbook", [dict(page=1, png_path=png, annotations=[note])],
                                                practice_problems=[dict(prompt="Show all steps", workspace_lines=32)])
        self.assertGreater(pages, 5)
        self.assertIn(b"Notes   /   Page 1", data)
        self.assertEqual(data.count(b"/Type /Page "), pages)

    def test_bad_host_key_not_offline(self):
        self.client.sync()
        self.ssh.connect.side_effect = sc.paramiko.SSHException("host key fingerprint mismatch")
        response = server.push_scribe_review_pdf("id")
        self.assertEqual(response["status"], "upload_failed")
        self.assertFalse((self.cache / "outbox").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows file security")
    def test_direct_cli_preserves_windows_acl(self):
        import ctypes
        import subprocess
        path = self.cache / "dummy-config"
        path.write_bytes(b"OTHER=demo")
        # Add a distinct, explicit local SYSTEM entry unlike the staging directory.
        subprocess.run(["icacls.exe", str(path), "/grant:r", "*S-1-5-18:(F)"],
                       check=True, capture_output=True)

        def dacl(file):
            info = ctypes.create_string_buffer(65536)
            used = ctypes.c_ulong()
            self.assertTrue(ctypes.windll.advapi32.GetFileSecurityW(
                str(file), 4, info, len(info), ctypes.byref(used)))
            return info.raw[:used.value]

        original = dacl(path)
        _, backup = sc.set_tailscale_ip("100.75.1.23", env_path=path)
        self.assertEqual(dacl(path), original)
        self.assertEqual(dacl(backup), original)
        self.assertEqual(backup.read_bytes(), b"OTHER=demo")

    def test_direct_endpoint_cli_and_backup(self):
        path = self.cache / ".env"
        secret = secrets.token_hex().encode()
        original = (b"\xef\xbb\xbf# keep\r\nKINDLE_PASSWORD=" + secret +
                    b"\r\nKINDLE_HOSTS=old:2022\r\nOTHER=keep")
        path.write_bytes(original)
        with patch.object(sc, "settings", side_effect=AssertionError), patch("builtins.print") as output:
            sc.main(["--set-tailscale-ip", "100.75.1.23"], env_path=path)
        expected = b"192.168.1.14:2022,100.75.1.23:2022"
        self.assertTrue(path.read_bytes() == original.replace(b"old:2022", expected) +
                        b"\r\nKINDLE_HOME_CONNECT_TIMEOUT=3\r\nKINDLE_REMOTE_CONNECT_TIMEOUT=12\r\n")
        self.assertTrue(next(self.cache.glob(".env.bak.*")).read_bytes() == original)
        self.assertNotIn(secret.decode(), str(output.call_args_list))
        self.ssh.connect.assert_not_called()

    def test_direct_cli_override_and_existing_timeouts(self):
        path = self.cache / ".env"
        path.write_bytes(b"KINDLE_HOME_CONNECT_TIMEOUT=5\nKINDLE_REMOTE_CONNECT_TIMEOUT=17\n")
        with patch("builtins.print"):
            for _ in range(2):
                sc.main(["--set-tailscale-ip", "100.100.12.7", "--home-host", "192.168.1.50:2022"], env_path=path)
        self.assertEqual(len(list(self.cache.glob(".env.bak.*"))), 2)
        self.assertEqual(path.read_text(), "KINDLE_HOME_CONNECT_TIMEOUT=5\nKINDLE_REMOTE_CONNECT_TIMEOUT=17\n"
                         "KINDLE_HOSTS=192.168.1.50:2022,100.100.12.7:2022\n")

    def test_direct_cli_rejects_invalid_input_before_write(self):
        path = self.cache / ".env"
        with patch("sys.stderr"):
            for bad in ("", "kindle.example", "100.90.0.256", "::1", "100.70.2.3:2022", "0.0.0.0",
                        "100.65.1.2\nOTHER=bad"):
                with self.assertRaises(SystemExit):
                    sc.main(["--set-tailscale-ip", bad], env_path=path)
            with self.assertRaises(SystemExit):
                sc.main(["--set-tailscale-ip", "100.75.1.23", "--home-host", "a,b:2022"], env_path=path)
        self.assertFalse(path.exists())

    def test_direct_tailnet_sync_and_review_using_cached_pin(self):
        key = sc.paramiko.ECDSAKey.generate()
        trusted = sc.paramiko.HostKeys()
        trusted.add("[192.168.1.14]:2022", key.get_name(), key)
        trusted.save(str(self.cache / "known_hosts"))
        hosts, _ = sc.set_tailscale_ip("100.75.1.23", env_path=self.cache / ".env")
        config = dict(self.client.config, KINDLE_HOSTS=hosts)
        self.enterContext(patch.object(server, "settings", return_value=config))
        attempts = []

        def connect(host, **options):
            attempts.append((host, options["port"], options["timeout"]))
            if host == "192.168.1.14":
                raise TimeoutError()
            policy = self.ssh.set_missing_host_key_policy.call_args.args[0]
            self.assertIsInstance(policy, sc.PinnedFingerprintPolicy)
            policy.missing_host_key(self.ssh, "[100.75.1.23]:2022", key)

        self.ssh.connect.side_effect = connect
        sync = server.sync_scribe_snapshot()
        self.assertTrue(sync["reachable"])
        from unittest.mock import MagicMock
        fs = self.mock_destination()
        result = server.push_scribe_review_pdf("id", summary="Direct test")
        self.assertTrue(result["ok"])
        self.assertTrue(fs[result["remote_path"]].startswith(b"%PDF-1.4"))
        self.assertEqual(sync["active_host"], "100.75.1.23:2022")
        self.assertEqual(result["active_host"], sync["active_host"])
        # Sticky host reuses the verified tailnet endpoint directly on the immediate follow-up call.
        self.assertEqual(attempts, [("192.168.1.14", 2022, 3.0), ("100.75.1.23", 2022, 12.0), ("100.75.1.23", 2022, 12.0)])

    def test_pull_pdoc_margin_recent_and_rescanfile(self):
        pdoc_id = "0123456789abcdef0123456789abcdef01234567!!PDOC!!PDOC!!notebook"
        self.client.sync()

        def fake_render(source, output):
            output.mkdir()
            for name in ("0001.png", "0002.png", "0003.png"):
                (output / name).write_bytes(PNG)
            return [0, 42, 15]

        self.sftp.lstat.return_value = SimpleNamespace(st_size=1, st_mode=stat.S_IFREG, st_mtime=1700000000)
        self.files[f"{sc.BOOKS}/{pdoc_id}/nbk"] = b"x"
        self.enterContext(patch.object(sc.nbk, "render", side_effect=fake_render))

        pulled = server.pull_scribe_notebook(pdoc_id)
        self.assertEqual(pulled["page_count"], 3)
        self.assertEqual(pulled["non_empty_pages"], [2, 3])
        self.assertEqual(pulled["strokes_per_page"], [0, 42, 15])
        blocks = server.read_scribe_notebook_page(pdoc_id, page=2)
        self.assertEqual([b.type for b in blocks], ["text", "image"])

        from unittest.mock import MagicMock
        fs = self.mock_destination()
        scan_cmds = []
        fake_ch = MagicMock()
        fake_ch.__enter__.return_value = fake_ch
        fake_ch.recv.return_value = b""
        fake_ch.recv_exit_status.return_value = 0
        fake_ch.exec_command.side_effect = lambda cmd: scan_cmds.append(cmd)
        self.sftp.get_channel.return_value.get_transport.return_value.open_session.return_value = fake_ch

        pushed = server.push_scribe_review_pdf(pdoc_id, page=2, remote_folder="Graded", filename="Test-PDOC.pdf")
        self.assertTrue(pushed["ok"], pushed)
        self.assertTrue(pushed["scanned"])
        self.assertTrue(any("reScanFile" in c and "Test-PDOC.pdf" in c for c in scan_cmds))
        self.assertTrue(fs["/mnt/us/documents/Graded/Test-PDOC.pdf"].startswith(b"%PDF-1.4"))

        # Test list_recent_scribe_work fast SSH stat path.
        stat_ch = MagicMock()
        stat_ch.__enter__.return_value = stat_ch
        stat_ch.recv.side_effect = [
            f"1700000100 999 {sc.BOOKS}/{pdoc_id}/nbk\n1700000050 555 {sc.BOOKS}/{UUID_NB}/nbk\n".encode(),
            b"",
        ]
        stat_ch.recv_exit_status.return_value = 0
        sql_ch = MagicMock()
        sql_ch.__enter__.return_value = sql_ch
        sql_ch.recv.return_value = b"*0123456789abcdef0123456789abcdef01234567||Sample-Sheet-v2|/mnt/us/documents/Graded/Sample-Sheet-v2.pdf\n"
        sql_ch.recv_exit_status.return_value = 0
        self.sftp.get_channel.return_value.get_transport.return_value.open_session.side_effect = [stat_ch, sql_ch]

        rec = server.list_recent_scribe_work(limit=5, include_book_margins=True)
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["notebooks"][0]["notebook_id"], pdoc_id)
        self.assertEqual(rec["notebooks"][0]["title"], "Sample-Sheet-v2")
        self.assertEqual(rec["notebooks"][0]["source_pdf"], "/mnt/us/documents/Graded/Sample-Sheet-v2.pdf")

    def test_practice_prompt_math_float_height_and_batch_prewarm(self):
        import pdf_review_builder as prb
        png = self.cache / "sample.png"
        png.write_bytes(PNG)
        batched = []

        def fake_render_many(items):
            batched.extend(items)

        def fake_render(text, width=1660, size=47, bold=False):
            return (str(png), float(width), 123.5)

        fake_katex = SimpleNamespace(render=fake_render, render_many=fake_render_many)
        self.enterContext(patch.object(prb, "katex_render", fake_katex))
        pdf, pages = prb.build_review_pdf(
            "nb1", "Title",
            [{"page": 1, "png_path": png, "question": "Solve $(z-i)^6 = 64$.", "annotations": []}],
            summary="Check $x^2=1$.",
            corrections=[{"problem": "Q3(b)", "question": "Solve $(z-i)^6 = 64$.", "fix": "$z = i + 2e^{ik\\pi/3}$"}],
            practice_problems=[{"prompt": "Prove $\\cos(3\\theta) = 4\\cos^3\\theta - 3\\cos\\theta$.",
                                "hint": "Use $e^{i\\theta}$.", "workspace_lines": 20}],
        )
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertGreaterEqual(pages, 3)
        self.assertIn(b"(QUESTION) Tj", pdf)
        # Prewarmed: page question, summary, correction question, correction fix, practice prompt, practice hint = 6
        self.assertEqual(len(batched), 6)

    def test_dashed_padded_highlights_margin_badges_and_page_question(self):
        import pdf_review_builder as prb
        self.client.sync()
        fs = self.mock_destination()
        # Two overlapping marks on the left side should get dashed padded frames and non-overlapping margin badges.
        marks = [
            {"x_pct": 0.25, "y_pct": 0.30, "w_pct": 0.20, "h_pct": 0.10, "label": "First", "comment": "Check sign"},
            {"x_pct": 0.30, "y_pct": 0.31, "w_pct": 0.15, "h_pct": 0.10, "label": "Second", "comment": "Check radius"},
        ]
        result = server.push_scribe_review_pdf(
            "id",
            annotations_json=[{"page": 1, "question": "Find all roots of z^3 = 1.", "annotations": marks}],
            corrections_json=[{"problem": "Q1", "question": "Find all roots of z^3 = 1.", "fix": "Cube roots of unity"}],
        )
        self.assertTrue(result["ok"], result)
        pdf = fs[result["remote_path"]]
        # Dashed rectangle pattern + dotted leader line + QUESTION callout header
        self.assertIn(b"[22 14] 0 d", pdf)
        self.assertIn(b"[8 10] 0 d", pdf)
        self.assertIn(b"(QUESTION) Tj", pdf)
        self.assertIn(b"(Find all roots of z^3 = 1.) Tj", pdf)
        self.assertIn(b"(Question   Find all roots of z^3 = 1.) Tj", pdf)
        # Margin badges must sit strictly in the left outer margin (x + 92 < ink_left - 18) and never collide vertically.
        import re as _re
        ink_match = _re.search(rb"q (\d+) 0 0 -\d+ (\d+) \d+ cm /Ink Do Q", pdf)
        self.assertIsNotNone(ink_match)
        ink_left = int(ink_match.group(2))
        badges = [(int(x), int(y)) for x, y in _re.findall(rb"q \.12 g (\d+) (\d+) 92 58 re f Q", pdf)]
        self.assertEqual(len(badges), 2)
        self.assertEqual(badges[0][0], badges[1][0])
        self.assertLess(badges[0][0] + 92, ink_left - 18)
        self.assertGreaterEqual(badges[1][1] - badges[0][1], 70)

    def test_summary_katex_to_plain_heading_no_overlap_and_word_wrap(self):
        import re as _re
        import pdf_review_builder as prb
        png = self.cache / "sample.png"
        png.write_bytes(PNG)
        fake_katex = SimpleNamespace(
            render=lambda text, width=1640, size=47, bold=False: (str(png), float(width), 150.0),
            render_many=lambda items: None,
        )
        self.enterContext(patch.object(prb, "katex_render", fake_katex))
        pdf, _ = prb.build_review_pdf(
            "nb1", "Title",
            [{"page": 1, "png_path": png, "annotations": []}],
            summary=r"Summary with math $\sin(4\pi/3) = -\frac{\sqrt{3}}{2}$.",
            corrections=[
                {"problem": "Q3(b) (z - i)^6 = 64", "mistake": "Dropped r = 2.", "fix": r"$z = i + 2e^{ik\pi/3}$"},
                {"problem": "Q3(c) z^2 / z_bar = i", "mistake": "Included z = 0."},
            ],
        )
        # KaTeX summary image bottom vs plain heading "01   Q3(b) ..." baseline:
        img_bottoms = [float(y) for y in _re.findall(rb"q [\d.]+ 0 0 -150\.0 100 ([\d.]+) cm /M\d+ Do Q", pdf)]
        h1_match = _re.search(rb"1 0 0 -1 100 (\d+) Tm \(01   Q3\\\(b\\\)", pdf)
        self.assertTrue(img_bottoms and h1_match)
        heading_top = int(h1_match.group(1)) - round(52 * 0.85)
        self.assertGreaterEqual(heading_top - img_bottoms[0], 60)
        # Word-level wrapping never splits words mid-word like "primit" / "ive" or "Wri" / "te".
        wrapped = list(prb.lines(
            "Q6 (*)(a): Let n >= 2. A complex number w is a primitive n-th root of unity. Write in full sentences.",
            size=52,
        ))
        for word in ("primitive", "unity.", "Write", "sentences."):
            self.assertTrue(any(word in row for row in wrapped), f"{word} was split across {wrapped}")

    def test_direct_kit_static_files(self):
        kit = ROOT_DIR / "tailscale-kit"
        for name in ("start", "stop", "install", "status"):
            script = (kit / "scripts" / f"ts-{name}.sh").read_bytes()
            self.assertTrue(script.startswith(b"#!/bin/sh\n") and script.endswith(b"\n"))
            self.assertNotIn(b"\r", script)
        for name in ("tailscale", "tailscaled"):
            binary = kit / "bin" / name
            if not binary.exists():
                continue  # Official Tailscale ARM binaries are downloaded separately (not bundled in git).
            with binary.open("rb") as stream:
                header = stream.read(20)
            self.assertEqual(header[:6], b"\x7fELF\x01\x01")
            self.assertEqual(struct.unpack_from("<H", header, 18)[0], 40)
