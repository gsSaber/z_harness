"""SWE-agent EditTool, adapted for isolated stdin requests. See NOTICE.md."""

import gzip
import hashlib
import io
import json
import os
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional

ROOT = Path("/")
SNIPPET_LINES = 4
DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
PROTECTED = os.O_NOFOLLOW | os.O_NONBLOCK
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | PROTECTED


@contextmanager
def parent_fd(path):
    """Resolve one component at a time without traversing symlinks."""
    root = ROOT / path.parts[1]
    fd = os.open(str(root), DIR)
    try:
        for part in path.parts[2:-1]:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, (path.name if len(path.parts) > 2 else ".")
    finally:
        os.close(fd)


def read_regular(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | PROTECTED, dir_fd=fd), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected a regular file without hard links.")
        return f.read(), stat.S_IMODE(info.st_mode) & 0o777


def list_items(fd, path, depth=2):
    """Non-hidden directory listing, like find -maxdepth 2, without a shell."""
    print(path)
    for name in sorted(os.listdir(fd)):
        if name.startswith("."):
            continue
        if depth > 1 and stat.S_ISDIR(
            os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        ):
            child = os.open(name, DIR, dir_fd=fd)
            try:
                list_items(child, path / name, depth - 1)
            finally:
                os.close(child)
        else:
            print(path / name)


class EditTool:
    def __init__(self, parent, name, content, mode, history_id):
        self.parent = parent
        self.name = name
        self.content = content
        self.mode = mode
        self.history_id = history_id
        self._encoding = "utf-8"

    def read_file(self, path):
        try:
            return self.content.decode("utf-8")
        except UnicodeDecodeError:
            self._encoding = "latin-1"
            return self.content.decode(self._encoding)

    def replace_bytes(self, content):
        if content is None:
            os.unlink(self.name, dir_fd=self.parent)
            return
        temp = ".swe-editor-" + secrets.token_hex(16)
        with os.fdopen(os.open(temp, CREATE, 0o600, dir_fd=self.parent), "wb") as f:
            try:
                f.write(content)
                f.flush()
                os.fchmod(f.fileno(), self.mode)
                if self.content is None:
                    os.link(
                        temp, self.name, src_dir_fd=self.parent, dst_dir_fd=self.parent
                    )
                else:
                    os.replace(
                        temp, self.name, src_dir_fd=self.parent, dst_dir_fd=self.parent
                    )
            finally:
                try:
                    os.unlink(temp, dir_fd=self.parent)
                except FileNotFoundError:
                    pass

    @contextmanager
    def history(self, path):
        # Keep snapshots in this container, never in the submitted tree.
        directory = ROOT / "tmp" / (".swe-editor-" + self.history_id)
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            pass
        fd = os.open(directory, DIR)
        try:
            prefix = hashlib.sha256(os.fsencode(path)).hexdigest() + "-"
            names = sorted(n for n in os.listdir(fd) if n.startswith(prefix))
            yield fd, prefix, names
        finally:
            os.close(fd)

    def write_file(self, path, text):
        new = text.encode(self._encoding)
        with self.history(path) as (fd, prefix, names):
            key = prefix + "%08d" % len(names)
            saved = os.open(key, CREATE, 0o600, dir_fd=fd)
            try:
                with os.fdopen(saved, "wb") as f:
                    f.write(hashlib.sha256(new).digest())
                    if self.content is not None:
                        f.write(gzip.compress(self.content, compresslevel=1))
                self.replace_bytes(new)
            except Exception:
                os.unlink(key, dir_fd=fd)
                raise

    def undo_edit(self, path: Path):
        with self.history(path) as (fd, _, names):
            if not names:
                raise ValueError("No edit history found for {}.".format(path))
            record, _ = read_regular(fd, names[-1])
            if hashlib.sha256(self.content).digest() != record[:32]:
                raise ValueError(
                    "File changed outside the editor. Inspect it before making another edit."
                )
            old = gzip.decompress(record[32:]) if record[32:] else None
            self.replace_bytes(old)
            os.unlink(names[-1], dir_fd=fd)
        print("Last edit to {} undone successfully.".format(path))
        if old is not None:
            self.content = old
            print(self._make_output(self.read_file(path), str(path)))

    def create_file(self, path: Path, file_text: str):
        self.write_file(path, file_text)
        print("File created successfully at: {}".format(path))

    def view(self, path: Path, view_range: Optional[List[int]] = None):
        file_content = self.read_file(path)
        if view_range:
            if len(view_range) != 2 or not all(isinstance(i, int) for i in view_range):
                print("Invalid `view_range`. It should be a list of two integers.")
                sys.exit(11)
            file_lines = file_content.split("\n")
            n_lines_file = len(file_lines)
            init_line, final_line = view_range
            if init_line < 1 or init_line > n_lines_file:
                print(
                    "Invalid `view_range`: {}. Its first element `{}` should be within the range of lines of the file: {}".format(
                        view_range, init_line, [1, n_lines_file]
                    )
                )
                sys.exit(12)
            if final_line > n_lines_file:
                print(
                    "Invalid `view_range`: {}. Its second element `{}` should be smaller than the number of lines in the file: `{}`".format(
                        view_range, final_line, n_lines_file
                    )
                )
                sys.exit(13)
            if final_line != -1 and final_line < init_line:
                print(
                    "Invalid `view_range`: {}. Its second element `{}` should be larger or equal than its first `{}`".format(
                        view_range, final_line, init_line
                    )
                )
                sys.exit(14)

            if final_line == -1:
                final_line = n_lines_file

            file_content = "\n".join(file_lines[init_line - 1 : final_line])
        else:
            init_line = 1
        print(self._make_output(file_content, str(path), init_line=init_line))

    def str_replace(self, path: Path, old_str: str, new_str: Optional[str]):
        """Implement the str_replace command, which replaces old_str with new_str in the file content"""
        # Read the file content
        file_content = self.read_file(path).expandtabs()
        old_str = old_str.expandtabs()
        new_str = new_str.expandtabs() if new_str is not None else ""

        # Check if old_str is unique in the file
        occurrences = file_content.count(old_str)
        if occurrences == 0:
            print(
                "No replacement was performed, old_str `{}` did not appear verbatim in {}.".format(
                    old_str, path
                )
            )
            sys.exit(15)
        elif occurrences > 1:
            file_content_lines = file_content.split("\n")
            lines = [
                idx + 1
                for idx, line in enumerate(file_content_lines)
                if old_str in line
            ]
            print(
                "No replacement was performed. Multiple occurrences of old_str `{}` in lines {}. Please ensure it is unique".format(
                    old_str, lines
                )
            )
            sys.exit(16)

        if new_str == old_str:
            print(
                "No replacement was performed, old_str `{}` is the same as new_str `{}`.".format(
                    old_str, new_str
                )
            )
            sys.exit(161)

        # Replace old_str with new_str
        new_file_content = file_content.replace(old_str, new_str)

        # Write the new content to the file
        self.write_file(path, new_file_content)

        replacement_line = file_content.split(old_str)[0].count("\n")
        start_line = max(1, replacement_line - SNIPPET_LINES)
        end_line = min(
            replacement_line + SNIPPET_LINES + new_str.count("\n"),
            len(new_file_content.splitlines()),
        )
        snippet = "\n".join(new_file_content.split("\n")[start_line - 1 : end_line])

        # Prepare the success message
        success_msg = "The file {} has been edited. ".format(path)
        success_msg += self._make_output(
            snippet, "a snippet of {}".format(path), start_line
        )
        success_msg += "Review the changes and make sure they are as expected. Edit the file again if necessary."

        print(success_msg)

    def insert(self, path: Path, insert_line: int, new_str: str):
        """Implement the insert command, which inserts new_str at the specified line in the file content."""
        file_text = self.read_file(path).expandtabs()
        new_str = new_str.expandtabs()
        file_text_lines = file_text.split("\n")
        n_lines_file = len(file_text_lines)

        if insert_line < 0 or insert_line > n_lines_file:
            print(
                "Invalid `insert_line` parameter: {}. It should be within the range of lines of the file: {}".format(
                    insert_line, [0, n_lines_file]
                )
            )
            sys.exit(17)

        new_str_lines = new_str.split("\n")
        new_file_text_lines = (
            file_text_lines[:insert_line]
            + new_str_lines
            + file_text_lines[insert_line:]
        )
        snippet_lines = (
            file_text_lines[max(0, insert_line - SNIPPET_LINES) : insert_line]
            + new_str_lines
            + file_text_lines[insert_line : insert_line + SNIPPET_LINES]
        )

        new_file_text = "\n".join(new_file_text_lines)
        snippet = "\n".join(snippet_lines)

        self.write_file(path, new_file_text)

        success_msg = "The file {} has been edited. ".format(path)
        success_msg += self._make_output(
            snippet,
            "a snippet of the edited file",
            max(1, insert_line - SNIPPET_LINES + 1),
        )
        success_msg += "Review the changes and make sure they are as expected (correct indentation, no duplicate lines, etc). Edit the file again if necessary."
        print(success_msg)

    def _make_output(
        self,
        file_content: str,
        file_descriptor: str,
        init_line: int = 1,
        expand_tabs: bool = True,
    ):
        """Generate output for the CLI based on the content of a file."""
        if expand_tabs:
            file_content = file_content.expandtabs()
        file_content = "\n".join(
            [
                "{:6}\t{}".format(i + init_line, line)
                for i, line in enumerate(file_content.split("\n"))
            ]
        )
        return (
            "Here's the result of running `cat -n` on {}:\n".format(file_descriptor)
            + file_content
            + "\n"
        )


def dispatch(history_id, args):
    path = Path(args["path"])
    if (
        path.parts[:2] not in (("/", "testbed"), ("/", "tmp"))
        or ".." in path.parts
        or ".git" in path.parts
    ):
        raise ValueError("Use a non-traversing path under /testbed or /tmp.")
    if len(history_id) != 32 or not all(c in "0123456789abcdef" for c in history_id):
        raise ValueError("Invalid editor session.")
    command = args["command"]
    with parent_fd(path) as (parent, name):
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if command != "create":
                raise ValueError("The path {} does not exist.".format(path))
            content, mode = None, 0o644
        else:
            if command == "create":
                raise ValueError(
                    "File already exists at: {}. Cannot overwrite files using command `create`.".format(
                        path
                    )
                )
            if stat.S_ISDIR(info.st_mode):
                if command != "view" or args.get("view_range") is not None:
                    raise ValueError(
                        "Only view without a view_range is valid for directories."
                    )
                fd = os.open(name, DIR, dir_fd=parent)
                try:
                    print(
                        "Here's the files and directories up to 2 levels deep in {}, excluding hidden items:".format(
                            path
                        )
                    )
                    list_items(fd, path)
                finally:
                    os.close(fd)
                return
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(
                    "Use a regular file. Links and special files are not supported."
                )
            content, mode = read_regular(parent, name)
        tool = EditTool(parent, name, content, mode, history_id)
        if command == "view":
            tool.view(path, args.get("view_range"))
        elif command == "create":
            tool.create_file(path, args["file_text"])
        elif command == "str_replace":
            tool.str_replace(path, args["old_str"], args.get("new_str"))
        elif command == "insert":
            tool.insert(path, args["insert_line"], args["new_str"])
        elif command == "undo_edit":
            tool.undo_edit(path)


if __name__ == "__main__":
    if not (ROOT / ".dockerenv").is_file():
        raise SystemExit("The editor requires a disposable task container.")
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    try:
        dispatch(*json.load(sys.stdin))
    except (OSError, UnicodeError, ValueError) as exc:
        print(exc)
        sys.exit(1)
