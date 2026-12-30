"""Offline launch checks, plus an opt-in local Docker process reaping probe."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from harness_v27.checks import Checks
from harness_v27.sandbox import Box, docker


def launch_args(box):
    """Use Box.start's actual docker run arguments, without requiring Git in the probe image."""
    inspect = SimpleNamespace(stdout=f"none {box.image}\n".encode())
    head = SimpleNamespace(stdout=b"fixture-head\n")
    with patch(
        "harness_v27.sandbox.docker", side_effect=[None, inspect, head, None]
    ) as call:
        try:
            box.start()
            return call.call_args_list[0].args
        finally:
            box.stop()


class ReaperLaunchTest(unittest.TestCase):
    def test_writer_and_replica_get_init_without_relaxing_limits(self):
        writer = Box("sha256:" + "1" * 64, "fixture-head")
        replica = Checks(writer, None).replica
        self.assertNotEqual(writer.name, replica.name)
        for box in (writer, replica):
            with self.subTest(box=box.name):
                args = launch_args(box)
                self.assertEqual(args[0], "run")
                self.assertEqual(
                    args[-4:], ("--entrypoint", "sleep", box.image, "4300")
                )
                self.assertEqual(args[:-4].count("--init"), 1)
                for option in (
                    "--pull=never",
                    "--network=none",
                    "--cap-drop=NET_RAW",
                    "--security-opt=no-new-privileges",
                    "--memory=5g",
                    "--cpus=2",
                    "--pids-limit=768",
                ):
                    self.assertIn(option, args[:-4])
                self.assertEqual(args[args.index("--ulimit") + 1], "core=0:0")


# A short-lived build driver exits without waiting for its children.
# Inspect only the eight PIDs it created in this disposable PID namespace.
ORPHANS = b"""
import json, os, time
from pathlib import Path

read_fd, write_fd = os.pipe()
parent = os.fork()
if not parent:
    os.close(read_fd)
    for _ in range(8):
        child = os.fork()
        if child == 0:
            os.close(write_fd)
            time.sleep(0.1)
            os._exit(0)
        os.write(write_fd, (str(child) + ' ').encode())
    os._exit(0)
os.close(write_fd)
assert os.waitpid(parent, 0) == (parent, 0)
with os.fdopen(read_fd) as reader:
    children = reader.read().split()
assert len(set(children)) == len(children) == 8
deadline = time.monotonic() + 3
while True:
    states = []
    for pid in children:
        try:
            stat = Path('/proc', pid, 'stat').read_text()
            states.append(stat.rsplit(')', 1)[1].split()[0])
        except FileNotFoundError:
            pass
    if not states or time.monotonic() >= deadline:
        break
    time.sleep(0.05)
print(json.dumps(dict(pid1=Path('/proc/1/comm').read_text().strip(),
                      children=len(children), remaining=len(states),
                      zombies=states.count('Z'))))
"""


def measure(image):
    args = launch_args(Box(image))
    cid = docker(*args).stdout.decode().strip()
    try:
        config = json.loads(
            docker("inspect", "--format", "{{json .HostConfig}}", cid).stdout
        )
        assert config["NetworkMode"] == "none"
        probe = docker(
            "exec",
            "-i",
            cid,
            "python3",
            "-I",
            "-S",
            "-B",
            "-",
            data=ORPHANS,
            timeout=15,
        )
        return dict(
            json.loads(probe.stdout),
            init=config.get("Init"),
            network=config["NetworkMode"],
            limit=config["PidsLimit"],
        )
    finally:
        docker("rm", "-fv", cid, timeout=16)


@unittest.skipUnless(
    os.getenv("HARNESS_REAPER_IMAGE"),
    "set HARNESS_REAPER_IMAGE to a local Linux image with python3 and sleep",
)
class ReaperContainerTest(unittest.TestCase):
    def test_orphaned_children_are_reaped(self):
        result = measure(os.environ["HARNESS_REAPER_IMAGE"])
        self.assertTrue(result["init"])
        self.assertEqual(result["limit"], 768)
        self.assertEqual(result["children"], 8)
        self.assertEqual(result["remaining"], 0, result)
