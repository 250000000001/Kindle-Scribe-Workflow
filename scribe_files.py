"""Read-only, on-demand Kindle SFTP browser for Windows."""
from pathlib import Path, PurePosixPath
import os
import queue
import re
import stat
import threading
import tkinter as tk
from tkinter import filedialog, ttk
from uuid import uuid4

from scribe_client import Scribe, ROOT

START = "/mnt/us"
DEST = ROOT / "downloads"
RESTRICTED = {"/dev", "/proc", "/sys", "/run", "/var/run", "/root/.ssh",
              "/var/local/tailscale", "/mnt/us/tailscale-kit/auth.key"}


def allowed(path):
    return not any(path == p or path.startswith(p + "/") for p in RESTRICTED)


def child(parent, name):
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise ValueError("Invalid remote filename")
    return parent.rstrip("/") + "/" + name


def entries(sftp, path):
    if not allowed(path):
        raise ValueError("This system folder is excluded")
    result = []
    for item in sftp.listdir_attr(path):
        full = child(path, item.filename)
        if not allowed(full) or not (stat.S_ISDIR(item.st_mode) or stat.S_ISREG(item.st_mode)):
            continue
        result.append((item.filename, stat.S_ISDIR(item.st_mode), item.st_size or 0))
    return sorted(result, key=lambda row: (not row[1], row[0].casefold()))


def local_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name or name in (".", ".."):
        raise ValueError("Unsafe destination name")
    return "_" + name if Path(name).is_reserved() else name


def copy_item(sftp, remote, folder, progress, cancel, depth=0):
    if cancel.is_set():
        raise InterruptedError()
    if depth > 40 or not allowed(remote):
        raise ValueError("Unsupported directory")
    src = sftp.lstat(remote)
    target = folder / local_name(PurePosixPath(remote).name)
    if os.path.lexists(target):
        raise FileExistsError(target.name)
    if stat.S_ISDIR(src.st_mode):
        target.mkdir()
        for name, _, _ in entries(sftp, remote):
            copy_item(sftp, child(remote, name), target, progress, cancel, depth+1)
        return
    if not stat.S_ISREG(src.st_mode):
        raise ValueError("Skipped link or special file")
    tmp = folder / (".scribe-" + uuid4().hex + ".part")
    def update(done, total):
        if cancel.is_set():
            raise InterruptedError()
        progress(f"{target.name}    {done:,} / {total:,} bytes")
    try:
        with tmp.open("xb") as stream:
            sftp.getfo(remote, stream, callback=update, max_concurrent_prefetch_requests=16)
        end = sftp.lstat(remote)
        if tmp.stat().st_size != src.st_size or (src.st_size, src.st_mtime) != (end.st_size, end.st_mtime):
            raise IOError("Source changed")
        tmp.rename(target)  # On Windows this fails if the destination already exists.
    finally:
        tmp.unlink(missing_ok=True)


class Browser:
    def __init__(self):
        self.root = root = tk.Tk()
        root.title("Scribe files")
        root.geometry("840x570")
        root.minsize(640, 390)
        root.configure(bg="#f5f6f8")
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.path, self.rows, self.busy = START, [], False
        self.location = tk.StringVar(value=START)
        self.status = tk.StringVar(value="Connecting…")
        strip = tk.Frame(root, bg="#193546", padx=20, pady=15)
        strip.pack(fill="x")
        tk.Label(strip, text="Kindle Scribe", bg="#193546", fg="white",
                 font=("Segoe UI", 16, "bold")).pack(side="left")
        tk.Label(strip, text="SFTP   /   Read only", bg="#193546", fg="#c0e4db",
                 font=("Segoe UI", 10)).pack(side="right")
        body = ttk.Frame(root, padding=16)
        body.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        for label, action in [("Up", self.up), ("Storage", lambda: self.open(START)),
                              ("Documents", lambda: self.open(START+"/documents")),
                              ("Notebooks", lambda: self.open(START+"/.notebooks")),
                              ("Root", lambda: self.open("/")), ("Refresh", lambda: self.open(self.path))]:
            ttk.Button(bar, text=label, command=action).pack(side="left", padx=(0,5))
        ttk.Label(body, textvariable=self.location, font=("Consolas", 11)).pack(anchor="w", pady=10)
        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        ttk.Style().configure("Treeview", rowheight=27, font=("Segoe UI", 10))
        self.tree = t = ttk.Treeview(table, columns=("name","type","size"), show="headings")
        for key, title, width in [("name","Name",460),("type","Type",95),("size","Size",100)]:
            t.heading(key, text=title, anchor="w")
            t.column(key, width=width)
        scroll = ttk.Scrollbar(table, command=t.yview)
        scroll.pack(side="right", fill="y")
        t.configure(yscrollcommand=scroll.set)
        t.pack(fill="both", expand=True)
        t.bind("<Double-1>", self.activate)
        t.bind("<Return>", self.activate)
        t.bind("<BackSpace>", lambda _: self.up())
        bottom = ttk.Frame(body)
        bottom.pack(fill="x", pady=(13,0))
        ttk.Button(bottom, text="Download selected…", command=self.download).pack(side="right")
        ttk.Button(bottom, text="Cancel", command=self.cancel.set).pack(side="right", padx=6)
        ttk.Label(bottom, textvariable=self.status, wraplength=450).pack(side="left")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.closing = False
        root.after(120, self.poll)
        self.open(START)

    def close(self):
        if self.busy:
            self.cancel.set()
            self.closing = True
            self.status.set("Disconnecting…")
        else:
            self.root.destroy()

    def up(self):
        self.open(str(PurePosixPath(self.path).parent))

    def activate(self, _):
        if self.busy or not self.tree.selection():
            return
        name, directory, _ = self.rows[int(self.tree.selection()[0])]
        if directory:
            self.open(child(self.path, name))
        else:
            self.download()

    def open(self, path):
        self.start(lambda s: (path, entries(s, path)))

    def download(self):
        if self.busy:
            return
        paths = [child(self.path, self.rows[int(i)][0]) for i in self.tree.selection()]
        if not paths:
            self.status.set("Select one or more files or folders first.")
            return
        DEST.mkdir(exist_ok=True)
        folder = filedialog.askdirectory(initialdir=DEST, title="Save a copy from the Scribe")
        if not folder:
            return
        def copy(s):
            for path in paths:
                copy_item(s, path, Path(folder), lambda msg: self.events.put(("progress", msg)), self.cancel)
            return f"Saved to {folder}"
        self.start(copy)

    def start(self, action):
        if self.busy:
            return
        self.cancel.clear()
        self.busy = True
        self.status.set("Connecting to the Scribe…")
        def work():
            try:
                trace = {}
                with Scribe().session(trace=trace) as s:
                    if self.cancel.is_set():
                        raise InterruptedError()
                    result = action(s)
                self.events.put(("done", (result, trace["active_host"])))
            except InterruptedError:
                self.events.put(("error", "Cancelled. Completed items remain on the PC."))
            except FileExistsError:
                self.events.put(("error", "Name already exists. Choose an empty folder."))
            except Exception as exc:
                self.events.put(("error", f"{type(exc).__name__}. Check access, wake the Scribe and retry."))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        while not self.events.empty():
            kind, data = self.events.get()
            if kind == "progress":
                self.status.set(data)
                continue
            self.busy = False
            if kind == "error":
                self.status.set(data)
                continue
            result, host = data
            if isinstance(result, tuple):
                self.path, self.rows = result
                self.location.set(self.path)
                self.tree.delete(*self.tree.get_children())
                for n,(name, folder, size) in enumerate(self.rows):
                    self.tree.insert("", "end", iid=str(n), values=(name, "Folder" if folder else "File",
                                     "" if folder else f"{size:,} B"))
                self.status.set(f"{len(self.rows)} items    •    {host}    •    Disconnected")
            else:
                self.status.set(result)
        if self.closing and not self.busy:
            self.root.destroy()
        else:
            self.root.after(120, self.poll)


if __name__ == "__main__":
    Browser().root.mainloop()
