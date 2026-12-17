"""Check, refresh, or watch 2022 Scribe dark-mode PDOC display over the pinned bridge."""
import argparse
import logging
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scribe_client import Scribe

LUA = Path(__file__).with_name("scribe_grid.lua").read_text("utf-8")
DISABLED = ROOT / "cache" / "display-watch.disabled"
STATUS = ROOT / "cache" / "display-watch.status"


def report(message):
    if sys.stdout:
        print(message, flush=True)
    if not STATUS.exists() or STATUS.read_text("utf-8").partition(" | ")[2] != message:
        STATUS.write_text(time.strftime("%Y-%m-%d %H:%M:%S") + " | " + message, encoding="utf-8")


def run(sftp, apply=False, watch=False):
    mode = "watch" if watch else "apply" if apply else "check"
    # The script runs from stdin and stays tied to this SSH channel. No remote install.
    command = "lua - " + mode + " <<'END_GRID'\n" + LUA + "\nEND_GRID\n"
    with sftp.get_channel().get_transport().open_session(timeout=8) as channel:
        channel.settimeout(35)
        channel.exec_command(command)
        stream = channel.makefile("rb")
        for raw in stream:
            line = raw.decode(errors="replace").strip()
            if not watch:
                print(line)
            elif DISABLED.exists():
                break
            elif line == "inactive":
                report("Scribe asleep. Disconnected.")
            elif line == "ready":
                report("Watching active reader")
            elif line.startswith("Rows refreshed"):
                report("Last correction " + time.strftime("%H:%M:%S") + " | " + line)
        if not DISABLED.exists() and channel.recv_exit_status():
            raise RuntimeError("Kindle display check failed")


def supervise():
    import ctypes
    mutex = ctypes.WinDLL("kernel32", use_last_error=True).CreateMutexW
    mutex.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    mutex.restype = ctypes.c_void_p
    lock = mutex(None, 0, r"Local\KindleScribeGridWatch")
    if not lock or ctypes.get_last_error() == 183:
        return
    logging.disable(logging.CRITICAL)
    backoff = 30
    while not DISABLED.exists():
        try:
            with Scribe().session() as sftp:
                run(sftp, watch=True)
            backoff = 90
        except Exception as exc:
            report("Waiting for Scribe (" + type(exc).__name__ + ")")
            backoff = min(300, backoff * 2)
        for _ in range(backoff):
            if DISABLED.exists():
                break
            time.sleep(1)
    report("Disabled")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true")
    group.add_argument("--watch", action="store_true")
    group.add_argument("--disable", action="store_true")
    group.add_argument("--enable", action="store_true")
    args = parser.parse_args()
    if args.disable:
        DISABLED.touch()
        report("Disabled")
    elif args.enable or args.watch:
        if args.enable:
            DISABLED.unlink(missing_ok=True)
        supervise()
    else:
        with Scribe().session() as session:
            run(session, args.apply)
