"""Run a pinned batch. Each solver has one process and one non-resumable attempt."""

import argparse
import json
import os
import signal
import time
import traceback
from concurrent import futures
from pathlib import Path

from .agent import Solver
from .ledger import Ledger, Stop, atomic, digest
from .model import Flash, client, preflight
from .sandbox import BASELINE, Box, project

HERE = Path(__file__).resolve().parent
COMP = HERE.parents[1] / "SWE-bench-Live/comparison"
NAME = "coding-harness-v2-deepseek-flash"
RELEASE = "v2.7"


def announce(root, *parts, flush=True):
    line = " ".join(str(p) for p in parts)
    with (root / "solver.log").open("a", encoding="utf-8") as sink:
        sink.write(line + "\n")
    print(line, flush=flush)


class WallStop(BaseException):
    pass


def expire(*_):
    raise WallStop()


def solve(job, review="risk", rerank="auto"):
    iid, issue, image, head, root = job
    folder = root / "results" / iid
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / "attempt.lock").open("x") as f:
        f.write(str(time.time()))
    work = Box(image, head)
    agent = None
    announce(root, "PREPARE", iid)
    try:
        for n in range(2):
            try:
                work.start()
                break
            except Exception:
                if n:
                    raise
                time.sleep(2)
                work = Box(image, head)
        signal.signal(signal.SIGALRM, expire)
        ledger = Ledger(folder)
        signal.setitimer(signal.ITIMER_REAL, 3585)
        ledger.event(
            "start",
            image=work.image,
            head=work.head,
            issue_sha=digest(issue),
            network="none",
            max_cny=3,
            max_seconds=3600,
        )
        announce(root, "SOLVING", iid)
        reason = "error"
        export = "unchecked"
        patch = b""
        try:
            with client() as http:
                agent = Solver(
                    issue,
                    work,
                    ledger,
                    Flash(ledger, http),
                    review=review,
                    rerank=rerank,
                )
                try:
                    reason = agent.run()
                except Stop as exc:
                    reason = str(exc)
                except Exception as exc:
                    ledger.event("internal_error", trace=traceback.format_exc()[-1800:])
                    reason = "internal_error_" + type(exc).__name__
                patch = agent.checks.select(agent.patch)
                patch, export = agent.checks.seal(agent.patch)
        except WallStop:
            reason = "hard_time"
            if agent:
                patch = agent.checks.select(agent.patch)
        except Exception as exc:
            ledger.event("export_exception", trace=traceback.format_exc()[-1800:])
            if agent:
                patch = agent.checks.select(agent.patch)
            reason = "exception_" + type(exc).__name__
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        rev = digest(patch)
        atomic(folder / "patch.diff", patch)
        ledger.snapshot()
        stats = dict(
            **ledger.summary(),
            turns=agent.turn if agent else 0,
            exit=reason,
            export=export,
            sha256=rev,
            bytes=len(patch),
            review=bool(agent and agent.reviewed),
            review_feedback=bool(agent and agent.review_text),
            restored=bool(agent and patch != agent.patch),
            checks=agent.checks.current(rev) if agent else [],
            risk=agent.last_note if agent else "",
        )
        selection = {}
        if agent:
            selection = {
                **agent.checks.selection,
                "exported": agent.checks.selection_state(patch),
                "working_choice_check": agent.choice_check,
            }
        ledger.event("sealed", **stats, selection=selection)
        atomic(folder / "status.json", stats)
        atomic(
            folder / "prediction.json",
            dict(instance_id=iid, model_name_or_path=NAME, model_patch=patch.decode()),
        )
        announce(
            root,
            "SEALED",
            iid,
            reason,
            export,
            stats["turns"],
            "calls",
            stats["calls"],
            "bytes",
            len(patch),
            "peak upper",
            stats["max_accounted_cny"],
            flush=True,
        )
        return iid
    finally:
        if agent:
            agent.checks.replica.stop()
        work.stop()


def plan(tasks, lock, root, selected):
    rows = list(map(json.loads, tasks.read_text().splitlines()))
    if len({r["instance_id"] for r in rows}) != len(rows):
        raise ValueError("duplicate instance")
    if selected and set(selected) - {r["instance_id"] for r in rows}:
        raise ValueError("unknown instance")
    pinned = json.loads(lock.read_text()) if lock else None
    if pinned and pinned["baseline_sha256"] != digest(BASELINE):
        raise ValueError("isolation profile changed")
    jobs = []
    for row in rows:
        iid = row["instance_id"]
        if selected and iid not in selected:
            continue
        image = project(row)
        head = None
        if pinned:
            item = pinned["instances"][iid]
            if image != item["docker_image"]:
                raise ValueError("image mismatch: " + iid)
            head = item["checkout"]
        jobs.append((iid, row["problem_statement"], image, head, root))
    return jobs


def freeze(root, tasks, model, workers, review, rerank="auto"):
    root.mkdir(parents=True, exist_ok=True)
    bundle = {f.name: digest(f.read_bytes()) for f in HERE.glob("*.py")}
    manifest = dict(
        release=RELEASE,
        model=model,
        files=bundle,
        baseline=digest(BASELINE),
        tasks=digest(tasks.read_bytes()),
        workers=workers,
        review=review,
        rerank=rerank,
    )
    path = root / "manifest.json"
    if path.exists() and json.loads(path.read_bytes()) != manifest:
        raise ValueError(
            "version or batch configuration changed, refusing to mix results"
        )
    frozen = root / "frozen" / "harness"
    frozen.mkdir(parents=True, exist_ok=True)
    for name, checksum in {**bundle, "baseline.sh": manifest["baseline"]}.items():
        dst = frozen / name
        if dst.exists():
            if digest(dst.read_bytes()) != checksum:
                raise ValueError("Frozen sources differ from this build")
        else:
            atomic(dst, (HERE / name).read_bytes())
    atomic(path, manifest)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--tasks",
        type=Path,
        help="JSONL of instance_id, problem_statement, docker_image",
    )
    ap.add_argument(
        "--lock", type=Path, help="optional pinned checkout manifest for custom tasks"
    )
    ap.add_argument(
        "--out",
        type=Path,
        help="batch folder (default runs/lite-v2.7 with suffixes for disabled options)",
    )
    ap.add_argument(
        "--review",
        choices=("risk", "off"),
        default="risk",
        help="one tool-free review if warranted, or none",
    )
    ap.add_argument(
        "--rerank",
        choices=("auto", "off"),
        default="auto",
        help="one optional Flash ranking of a broad search before editing, or none",
    )
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--ids", nargs="+")
    ap.add_argument(
        "--execute",
        action="store_true",
        help="allow paid calls, max 3 yuan per instance",
    )
    args = ap.parse_args()
    if args.out is None:
        suffix = ("-no-review" if args.review == "off" else "") + (
            "-no-rerank" if args.rerank == "off" else ""
        )
        args.out = Path("runs/lite-v2.7" + suffix)
    if args.workers < 1:
        ap.error("workers must be positive")
    os.umask(0o077)
    tasks = args.tasks or COMP / "tasks.jsonl"
    lock = args.lock or (
        COMP / "checkout-verification.json" if not args.tasks else None
    )
    jobs = plan(tasks, lock, args.out, args.ids)
    if (
        not args.tasks
        and not args.ids
        and [j[0] for j in jobs] != (COMP / "instances.txt").read_text().splitlines()
    ):
        raise ValueError("reference 15-task mismatch")
    jobs = [
        j for j in jobs if not (args.out / "results" / j[0] / "attempt.lock").exists()
    ]
    print(
        "bash(command), review", args.review, "rerank", args.rerank, "output", args.out
    )
    print(len(jobs), "not started, maximum incremental CNY", 3 * len(jobs), flush=True)
    if not jobs or not args.execute:
        return
    model = preflight(len(jobs))
    freeze(args.out, tasks, model, args.workers, args.review, args.rerank)
    errors = []
    with futures.ProcessPoolExecutor(max_workers=args.workers) as pool:
        handles = {pool.submit(solve, j, args.review, args.rerank): j[0] for j in jobs}
        for fut in futures.as_completed(handles):
            try:
                fut.result()
            except Exception as exc:
                errors.append(handles[fut])
                announce(
                    args.out,
                    "FAILED",
                    handles[fut],
                    type(exc).__name__,
                    str(exc)[:500],
                    flush=True,
                )
    if errors:
        raise SystemExit("Failed tasks " + str(errors))


if __name__ == "__main__":
    main()
