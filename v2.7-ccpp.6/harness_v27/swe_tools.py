"""SWE-agent tools on the existing isolated work box, with no extra deployment."""

import json
import secrets
from pathlib import Path, PurePosixPath

from .review_material import display_diff

_ASSETS = Path(__file__).with_name("swe_assets")
_EDITOR = (_ASSETS / "editor.py").read_text(encoding="utf-8")
_REVIEW = (_ASSETS / "submit_review.txt").read_text(encoding="utf-8")
_COMMANDS = {
    "view": (),
    "create": ("file_text",),
    "insert": ("insert_line", "new_str"),
    "str_replace": ("old_str",),
    "undo_edit": (),
}
_KEYS = {
    "command",
    "path",
    "file_text",
    "insert_line",
    "view_range",
    "old_str",
    "new_str",
}


def _validate(args):
    if not isinstance(args, dict) or set(args) - _KEYS:
        raise ValueError("Unexpected str_replace_editor arguments.")
    cmd, path = args.get("command"), args.get("path")
    if not isinstance(cmd, str) or cmd not in _COMMANDS:
        raise ValueError("Expected view, create, insert, str_replace or undo_edit.")
    if not isinstance(path, str) or any(c in path for c in "\0\n\r"):
        raise ValueError("Expected a file or directory path.")
    parts = PurePosixPath(path).parts
    if parts[:2] not in (("/", "testbed"), ("/", "tmp")) or any(
        p in ("..", ".git") or p.startswith(".swe-editor-") for p in parts
    ):
        raise ValueError(
            "Use an absolute path under /testbed or /tmp. Git metadata is off limits."
        )
    for key in _COMMANDS[cmd]:
        if args.get(key) is None:
            raise ValueError(f"Parameter `{key}` is required for command: {cmd}")
    for key in ("file_text", "old_str", "new_str"):
        if args.get(key) is not None and not isinstance(args[key], str):
            raise ValueError(f"{key} must be a string.")
    if args.get("insert_line") is not None and type(args["insert_line"]) is not int:
        raise ValueError("insert_line must be an integer.")
    span = args.get("view_range")
    if span is not None and not (
        isinstance(span, list) and len(span) == 2 and all(type(i) is int for i in span)
    ):
        raise ValueError("view_range must be a pair of integers.")


class SweTools:
    def __init__(self, work):
        self.work = work
        self._history_id = secrets.token_hex(16)
        self._reviewed = False

    def editor(self, args: dict) -> str:
        _validate(args)
        # All path, text and history operations happen in the disposable box.
        # Only the bundled helper is executable. Arguments, including editor
        # text that looks like shell syntax, are passed as data on stdin.
        payload = json.dumps([self._history_id, args], ensure_ascii=True).encode(
            "ascii"
        )
        result = self.work.raw(
            ["/usr/bin/python3", "-I", "-S", "-B", "-c", _EDITOR],
            data=payload,
            timeout=60,
        )
        if result.returncode:
            message = (result.stdout or result.stderr).decode(errors="replace").strip()
            raise ValueError(
                message or f"Editor exited with status {result.returncode}"
            )
        return result.stdout.decode(errors="replace")

    def submit(self, patch: bytes) -> tuple[bool, str]:
        """SWE-agent review_on_submit_m with one review stage for this solver.

        The caller owns the working diff, verification and final export. Do
        not stage files, write a patch in the worktree or touch the index.
        """
        text = patch.decode("utf-8", errors="backslashreplace")
        if not self._reviewed:
            self._reviewed = True
            return False, _REVIEW.replace("{{diff}}", display_diff(text, 24000)) + "\n"
        return (
            True,
            "<<SWE_AGENT_SUBMISSION>>\n" + text + "\n<<SWE_AGENT_SUBMISSION>>\n",
        )
