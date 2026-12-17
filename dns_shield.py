"""Single-question UDP DNS allowlist."""
import argparse
import ipaddress
import re
import socket
import socketserver
import struct

DEFAULTS = ("kindlemodding.org", "github.com", "githubusercontent.com")
HEADER = struct.Struct("!6H")


def extra_domain(value):
    value = value.lower().removesuffix(".")
    if (not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}", value)
            or len(value) > 253 or value in {"co.uk", "com.au", "co.jp"}
            or re.search(r"amazon|amzn|cloudfront|kindle(?!modding\.org$)|(^|\.)aws", value)):
        raise argparse.ArgumentTypeError("Use a specific non-Amazon DNS domain")
    return value


def question(packet):
    _, flags, count, *_ = HEADER.unpack_from(packet)
    if flags & 0x7800 or count != 1:
        raise ValueError
    pos, labels = 12, []
    while True:
        size = packet[pos]
        pos += 1
        if not size:
            break
        label = packet[pos:pos + size]
        if size > 63 or not re.fullmatch(rb"[a-zA-Z0-9_-]+", label):
            raise ValueError
        labels.append(label.decode("ascii").lower())
        pos += size
    if pos > 267 or pos + 4 > len(packet):
        raise ValueError
    return ".".join(labels), pos + 4


def resolve(packet, allow, upstream):
    if len(packet) < 12:
        return
    tx, flags, _, answers, authority, additional = HEADER.unpack_from(packet)
    if flags & 0x8000:
        return

    def error(rcode, end=12):
        return HEADER.pack(tx, 0x8080 | (flags & 0x110) | rcode,
                           int(end > 12), 0, 0, 0) + packet[12:end]

    try:
        name, end = question(packet)
        if answers or authority or additional > 1:
            return error(1)
        if additional:  # Only a single EDNS OPT may follow the question.
            if (packet[end:end+3] != b"\x00\x00\x29" or
                    end + 11 + struct.unpack_from("!H", packet, end+9)[0] != len(packet)):
                return error(1)
        elif end != len(packet):
            return error(1)
    except (IndexError, ValueError, struct.error):
        return error(1)
    if not any(name == item or name.endswith("." + item) for item in allow):
        print("[BLOCK]", name or ".", flush=True)
        return error(3, end)
    print("[ALLOW]", name, flush=True)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2)
            sock.connect(upstream)
            sock.send(packet)
            reply = sock.recv(65535)
            if (reply[:2] == packet[:2] and reply[2] & 128 and
                    question(reply)[0] == name and reply[end-4:end] == packet[end-4:end]):
                return reply
    except (OSError, ValueError, IndexError, struct.error):
        pass
    return error(2, end)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        packet, sock = self.request
        reply = resolve(packet, self.server.allow, self.server.upstream)
        if reply:
            sock.sendto(reply, self.client_address)


class Shield(socketserver.UDPServer):
    max_packet_size = 65535

    def __init__(self, address, upstream=("1.1.1.1", 53), extra=()):
        self.upstream = upstream
        self.allow = DEFAULTS + tuple(extra_domain(x) for x in extra)
        super().__init__(address, Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=53)
    parser.add_argument("--upstream", default="1.1.1.1", help="IPv4[:port]")
    parser.add_argument("--allow", action="append", type=extra_domain, default=[])
    args = parser.parse_args()
    ip, _, port = args.upstream.partition(":")
    with Shield((args.host, args.port), (str(ipaddress.IPv4Address(ip)), int(port or 53)), args.allow) as server:
        print("DNS ready on", server.server_address, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
