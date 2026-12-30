"""Host end of the writer-only Docker channel. No local shell interpreter."""

import json
import os
import select
import subprocess as sp
import time
from pathlib import Path

WORKER = Path(__file__).with_name("shell_worker.py").read_text(encoding="utf-8")


class WriterSession:
    def __init__(self, docker, name):
        self.argv = [
            *docker,
            "exec",
            "-i",
            "-w",
            "/testbed",
            name,
            "/usr/bin/python3",
            "-I",
            "-S",
            "-B",
            "-u",
            "-c",
            WORKER,
        ]
        self.process = None
        self.generation = 0

    def close(self):
        child, self.process = self.process, None
        if child is None:
            return
        try:
            child.stdin.close()
        except OSError:
            pass
        try:
            child.wait(timeout=3)
        except sp.TimeoutExpired:
            child.kill()
            child.wait()
        finally:
            child.stdout.close()

    def _response(self, deadline):
        # Read by length, not by scraping prompts or matching user output.
        data = bytearray()
        header = None
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.process.stdout], [], [], left)[0]:
                raise sp.TimeoutExpired("writer channel", 0)
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise OSError("writer channel closed")
            data.extend(chunk)
            if header is None:
                pos = data.find(b"\n")
                if pos < 0:
                    if len(data) > 65536:
                        raise ValueError("invalid header")
                    continue
                header = json.loads(data[:pos])
                del data[: pos + 1]
                if not isinstance(header, dict) or any(
                    type(header.get(k)) is not int or header[k] < 0
                    for k in ("code", "out", "err")
                ):
                    raise ValueError("invalid result")
                if (
                    any(
                        not isinstance(header.get(k), str)
                        for k in ("restart_reason", "cwd_before", "cwd_after")
                    )
                    or type(header.get("base_environment")) is not bool
                ):
                    raise ValueError("invalid session metadata")
            total = header["out"] + header["err"]
            if len(data) > total:
                raise ValueError("unexpected result length")
            if len(data) == total:
                n = header.pop("out")
                header.pop("err")
                return header, bytes(data[:n]), bytes(data[n:])

    def run(self, command, timeout):
        if self.process is None:
            self.process = sp.Popen(
                self.argv, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL
            )
            self.generation += 1
        try:
            end = time.monotonic() + timeout + 10
            self.process.stdin.write(json.dumps([command, timeout]).encode() + b"\n")
            self.process.stdin.flush()
            meta, out, err = self._response(end)
        except (OSError, ValueError, sp.TimeoutExpired) as exc:
            meta = dict(
                code=124 if isinstance(exc, sp.TimeoutExpired) else 125,
                restart_reason="transport_timeout"
                if isinstance(exc, sp.TimeoutExpired)
                else "transport_error",
                cwd_before="",
                cwd_after="",
                base_environment=False,
            )
            out = err = b""
        if meta["restart_reason"]:
            self.close()
        meta.update(generation=self.generation, execution="persistent")
        return meta, out, err
