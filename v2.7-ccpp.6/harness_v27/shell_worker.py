"""Container-only bridge for the writer's single, noninteractive Bash process.

Its stdin/stdout are a private data channel to docker exec. Bash reads no
model input on its own stdin during an action. A fresh pair of anonymous
output files per action separates binary data and late background writes
from the next response. No caller paths or task files are opened on the host.
"""

import json
import os
import secrets
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time


def cwd(shell):
    try:
        return os.readlink(f"/proc/{shell.pid}/cwd")
    except OSError:
        return ""


def stop(shell):
    # Exit, exec, and timeout can all leave children in the old process group.
    try:
        os.killpg(shell.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    shell.wait(timeout=3)
    shell.stdin.close()
    shell.stdout.close()


def proc_file(f):
    return f"/proc/{os.getpid()}/fd/{f.fileno()}"


def capture(f):
    n = os.fstat(f.fileno()).st_size
    f.seek(0)
    return f.read(n)


def wait_for_status(shell, token, deadline):
    line = bytearray()
    while True:
        if shell.poll() is not None:
            rc = shell.returncode
            return rc if rc >= 0 else 128 - rc, "shell_exit"
        left = deadline - time.monotonic()
        if left <= 0:
            return 124, "timeout"
        if not select.select([shell.stdout], [], [], min(left, 0.1))[0]:
            continue
        block = os.read(shell.stdout.fileno(), 256)
        if not block:
            # stdout may close a moment before the kernel publishes exit status.
            try:
                rc = shell.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                return 125, "stream_closed"
            return rc if rc >= 0 else 128 - rc, "shell_exit"
        line.extend(block)
        if len(line) > 128:
            return 125, "protocol_error"
        if b"\n" in line:
            key, _, code = line.rstrip(b"\n").partition(b":")
            if key == token and code.isdigit() and int(code) <= 255:
                return int(code), ""
            return 125, "protocol_error"


def signature(state):
    # This in-container comparison only gates reuse of direct test observations.
    # Never send environment values or function definitions outside the worker.
    return tuple(
        line
        for line in capture(state).splitlines()
        if line.partition(b"=")[0]
        not in (b"declare -x PWD", b"declare -x OLDPWD", b"declare -x _")
    )


def scratch():
    # The guest can run Python 3.8 even if the host requires 3.11+.
    return tempfile.TemporaryFile(dir="/tmp")


def serve():
    if not os.path.isfile("/.dockerenv") or os.getcwd() != "/testbed":
        raise SystemExit("Writer needs its disposable Docker checkout")
    token = secrets.token_hex(16)
    report = "__harness_" + token
    with scratch() as state:
        shell = subprocess.Popen(
            ["bash", "--noprofile", "--norc", "-o", "pipefail", "-s"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            # Preserve the previous command's $? and keep the control marker off
            # both action streams. The function name is unique for each session.
            definition = (
                f"{report}() {{ "
                "{ builtin export -p; builtin declare -F; builtin alias -p; "
                "builtin set +o; builtin shopt -p || :; builtin umask; } "
                f">| {proc_file(state)}; "
                f'builtin printf \'{token}:%d\\n\' "$1"; return "$1"; }}\n'
                f"{report} 0\n"
            )
            shell.stdin.write(definition.encode())
            shell.stdin.flush()
            if wait_for_status(shell, token.encode(), time.monotonic() + 5) != (0, ""):
                raise RuntimeError("Bash did not start")
            baseline = signature(state)
            if not baseline:
                raise RuntimeError("Cannot observe shell state")
            for line in sys.stdin.buffer:
                command, timeout = json.loads(line)
                before = cwd(shell)
                clean_before = signature(state) == baseline
                with scratch() as out, scratch() as err:
                    # Evaluate in this shell, not a subshell. Only the script
                    # argument is model-supplied. Neither filenames nor framing
                    # are spliced into the script being evaluated.
                    text = (
                        f"builtin eval -- {shlex.quote(command)} </dev/null "
                        f">|{proc_file(out)} 2>|{proc_file(err)}\n"
                        f'{report} "$?"\n'
                    )
                    deadline = time.monotonic() + timeout
                    try:
                        shell.stdin.write(text.encode())
                        shell.stdin.flush()
                        rc, reason = wait_for_status(shell, token.encode(), deadline)
                    except BrokenPipeError:
                        rc, reason = 125, "stream_closed"
                    after = cwd(shell) if not reason else ""
                    clean_after = not reason and signature(state) == baseline
                    if reason:
                        stop(shell)
                        shell = None
                    stdout, stderr = capture(out), capture(err)
                    header = dict(
                        code=rc,
                        out=len(stdout),
                        err=len(stderr),
                        cwd_before=before,
                        cwd_after=after,
                        restart_reason=reason,
                        base_environment=clean_before and clean_after,
                    )
                    stream = sys.stdout.buffer
                    stream.write(json.dumps(header).encode() + b"\n")
                    stream.write(stdout)
                    stream.write(stderr)
                    stream.flush()
                    if reason:
                        break
        finally:
            if shell is not None:
                stop(shell)


if __name__ == "__main__":
    serve()
