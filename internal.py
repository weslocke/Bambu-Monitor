"""The printer's internal storage: timelapses and sliced model files that are not on a USB stick or SD card.

FTPS (port 990) only shows the stick or card. Bambu Studio's file browser reads the internal storage of the
newer models over TLS on port 6000, with the same user and access code. The messages were worked out by the
open-bamboo-networking project (https://github.com/ClusterM/open-bamboo-networking, research/06.04 and 09.06);
this is a separate implementation of the few that are needed here.

Every message is a 16-byte header (payload length, kind, counter, zero; little-endian) and a payload: JSON,
and for file contents an empty line and the bytes after it. Tested on a P2S and a P3C. On the A1 and P1
series port 6000 is the camera.
"""
import hashlib
import json
import socket
import ssl
import struct
from collections import namedtuple

import bambu_models

PORT = 6000
USER = "bblp"
TIMEOUT = 30
MAX_MESSAGE = 16 * 1024 * 1024      # far above what a printer sends at once
LOGIN, REQUEST = 0x0101013F, 0x0102013F
SETUP, COMMAND = 0x3003, 0x3001
LIST, DELETE, DOWNLOAD, ABILITY = 1, 3, 4, 7
OK, MORE, NO_STORAGE = 0, 1, 17

File = namedtuple("File", "path size task time")   # task: task_id of its print, or None; time: seconds since 1970


class Error(OSError):
    """The printer refused, or answered with something else than expected."""


def supported(cfg):
    """Whether port 6000 of this printer can be its file service."""
    return bambu_models.printer_camera(cfg) != bambu_models.TCP6000


class Storage:
    """One session with a printer. Use as a context manager. Every failure is an OSError."""

    def __init__(self, host, access_code, timeout=TIMEOUT):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE   # the printer uses a self-signed certificate
        self.count = self.sequence = 0
        sock = socket.create_connection((host, PORT), timeout)
        try:
            self.sock = ctx.wrap_socket(sock, server_hostname=host)
        except BaseException:
            sock.close()
            raise
        try:
            self._send(LOGIN, USER.encode().ljust(8, b"\0") + access_code.encode()[:8].ljust(8, b"\0"))
            if any(self._receive()):
                raise Error("the printer refused the login on port 6000")
            self._send(REQUEST, json.dumps({"sequence": 0, "mtype": SETUP, "req": {
                "t_av": 1, "mtype": COMMAND, "peer_t": 3, "pid": "bambumon", "ver": "02.03.00.00"}}).encode())
            answer, _data = self._message()
            if answer.get("result") != OK:
                raise Error(f"the printer refused the session on port 6000 (result {answer.get('result')})")
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self.sock.close()

    # ----- messages -----

    def _send(self, kind, payload):
        self.sock.sendall(struct.pack("<IIII", len(payload), kind, self.count, 0) + payload)
        self.count += 1

    def _read(self, n):
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise Error("the printer closed the connection on port 6000")
            out += chunk
        return bytes(out)

    def _receive(self):
        size = struct.unpack("<I", self._read(16)[:4])[0]
        if size > MAX_MESSAGE:
            raise Error("unexpected answer on port 6000")
        return self._read(size)

    def _message(self):
        """(JSON object, the bytes after it)."""
        head, _sep, data = self._receive().partition(b"\n\n")
        try:
            answer = json.loads(head)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise Error("unexpected answer on port 6000")
        return answer, data

    def _ask(self, command, req):
        """The answers to one request: one, or several for a download. Yields (result, reply, bytes)."""
        self.sequence += 1
        self._send(REQUEST, json.dumps({"mtype": COMMAND, "cmdtype": command, "sequence": self.sequence,
                                        "req": req}).encode())
        while True:
            answer, data = self._message()
            if answer.get("sequence") != self.sequence or answer.get("cmdtype") != command:
                continue   # a notice about something else
            reply = answer.get("reply")
            yield answer.get("result"), reply if isinstance(reply, dict) else {}, data
            if answer.get("result") != MORE:
                return

    # ----- files -----

    def _list(self, kind):
        result, reply, _data = next(self._ask(LIST, {"api_version": 2, "notify": "DETAIL", "type": kind,
                                                     "storage": "internal"}))
        if result == NO_STORAGE:
            return {}
        if result != OK:
            raise Error(f"the printer does not list its internal storage (result {result})")
        out = {}
        for f in reply.get("file_lists") or []:
            try:
                name, path, size, when = str(f["name"]), str(f["path"]), int(f["size"]), int(f.get("time") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            task = str(f.get("subtask_id") or "")
            if path.startswith("/userdata/"):   # a printer without internal storage may answer with the stick
                out[name] = File(path, size, task if task not in ("", "0") else None, when)
        return out

    def timelapses(self):
        """{name: File}"""
        return self._list("timelapse")

    def models(self):
        """({name: File} of the sliced files, whether this printer lets them be downloaded from here)."""
        _result, reply, _data = next(self._ask(ABILITY, {"peer": "studio", "api_version": 3, "peer_t": 3}))
        return self._list("model"), reply.get("allow_internal_model_download") is True

    def fetch(self, path, dest):
        """Downloads one file to `dest` and returns the number of bytes written. Checks the printer's checksum."""
        md5, want = hashlib.md5(usedforsecurity=False), None
        with open(dest, "wb") as fh:
            for result, reply, data in self._ask(DOWNLOAD, {"path": path, "offset": 0}):
                if result not in (OK, MORE):
                    raise Error(f"the printer refused the download (result {result})")
                fh.write(data)
                md5.update(data)
                want = reply.get("file_md5") or want
            if want and str(want).lower() != md5.hexdigest():
                raise Error("the download does not match the printer's checksum")
            return fh.tell()

    def delete(self, path):
        result, _reply, _data = next(self._ask(DELETE, {"paths": [path]}))
        return result == OK
