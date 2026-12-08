"""riso_i3 — a minimal i3 IPC client, spoken directly over the socket.

python3-i3ipc would mean another dependency; the protocol is small enough to
speak natively. Wire format, little-endian:

    "i3-ipc" | payload length (u32) | message type (u32) | payload

Two connections are used: a blocking one for requests, and a non-blocking one
that carries the event subscription and is read from the GLib main loop. The
event reader drains *every* complete message per wakeup: reading only one
leaves the rest sitting in the buffer, where nothing would wake the loop for
them until the next, unrelated, event.
"""

import json
import os
import socket
import struct

MAGIC = b"i3-ipc"
_HDR = struct.Struct("=6sII")

RUN_COMMAND = 0
GET_WORKSPACES = 1
SUBSCRIBE = 2
GET_TREE = 4

EVENT_MASK = 0x80000000
EV_WORKSPACE = 0
EV_WINDOW = 3
EV_SHUTDOWN = 6


def socket_path():
    """The i3 socket: $I3SOCK when it exists, else ask i3 (one fork)."""
    path = os.environ.get("I3SOCK")
    if path and os.path.exists(path):
        return path
    try:
        import subprocess
        out = subprocess.run(["i3", "--get-socketpath"], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        if out and os.path.exists(out):
            os.environ["I3SOCK"] = out
            return out
    except Exception:
        pass
    return None


def _decode(body):
    try:
        return json.loads(body.decode("utf-8", "replace")) if body else {}
    except ValueError:
        return {}


class I3(object):
    """A request connection. Blocking, with a short timeout."""

    def __init__(self, path=None, timeout=3.0):
        self.path = path or socket_path()
        if not self.path:
            raise ConnectionError("no i3 socket found")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(self.path)

    def _read(self, n):
        chunks, got = [], 0
        while got < n:
            chunk = self.sock.recv(n - got)
            if not chunk:
                raise ConnectionError("i3 closed the connection")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def request(self, mtype, payload=""):
        data = payload.encode() if isinstance(payload, str) else payload
        self.sock.sendall(_HDR.pack(MAGIC, len(data), mtype) + data)
        while True:
            magic, length, got = _HDR.unpack(self._read(_HDR.size))
            if magic != MAGIC:
                raise ConnectionError("bad i3 IPC magic")
            body = self._read(length) if length else b""
            if not got & EVENT_MASK:
                return _decode(body)

    def command(self, cmd):
        return self.request(RUN_COMMAND, cmd)

    def workspaces(self):
        data = self.request(GET_WORKSPACES)
        return data if isinstance(data, list) else []

    def tree(self):
        return self.request(GET_TREE)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class EventStream(object):
    """A non-blocking subscription. Call feed() when the socket is readable."""

    def __init__(self, events, path=None):
        self.path = path or socket_path()
        if not self.path:
            raise ConnectionError("no i3 socket found")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3.0)
        self.sock.connect(self.path)
        body = json.dumps(events).encode()
        self.sock.sendall(_HDR.pack(MAGIC, len(body), SUBSCRIBE) + body)
        self.sock.setblocking(False)
        self.buf = bytearray()

    def fileno(self):
        return self.sock.fileno()

    def feed(self):
        """Read what is available; return every complete (type, payload).

        Raises ConnectionError when i3 has gone away.
        """
        while True:
            try:
                chunk = self.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                raise ConnectionError(str(exc))
            if not chunk:
                raise ConnectionError("i3 closed the connection")
            self.buf += chunk
            if len(chunk) < 65536:
                break
        out = []
        while len(self.buf) >= _HDR.size:
            magic, length, mtype = _HDR.unpack_from(self.buf)
            if magic != MAGIC:
                raise ConnectionError("bad i3 IPC magic")
            end = _HDR.size + length
            if len(self.buf) < end:
                break
            body = bytes(self.buf[_HDR.size:end])
            del self.buf[:end]
            if mtype & EVENT_MASK:
                out.append((mtype & ~EVENT_MASK, _decode(body)))
        return out

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def find_focused(node):
    """The focused node of a GET_TREE reply, with its parent: (node, parent)."""
    stack = [(node, None)]
    while stack:
        n, parent = stack.pop()
        if n.get("focused"):
            return n, parent
        for key in ("nodes", "floating_nodes"):
            for child in n.get(key) or ():
                stack.append((child, n))
    return None, None


def has_windows(node):
    """True when the subtree holds at least one client window."""
    stack = [node]
    while stack:
        n = stack.pop()
        if n.get("window"):
            return True
        stack.extend(n.get("nodes") or ())
        stack.extend(n.get("floating_nodes") or ())
    return False
