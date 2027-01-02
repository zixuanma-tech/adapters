"""Replay the candidate with the pinned CPB engine on the Linux Docker host."""

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from harbor.models.verifier.result import VerifierResult
from harbor.verifier.base import BaseVerifier

from .release import REVISION, catalog, corpus, harness, reference, release

DEFAULT_PAIRS = 8


def patch_command(task):
    return (
        "git add -N --all && git -c core.fileMode=false diff --binary "
        f"--no-renames --no-ext-diff --no-textconv {task['base_commit']}"
    )


def filter_build_files(raw, initial, tid):
    # Match whole diff blocks, including paths and contents. An agent can edit
    # a generated file, stage it or commit it, and the change must survive.
    boundary = rb"(?m)(?=^diff --git )"
    original = set(re.split(boundary, initial))
    kept = []
    for block in re.split(boundary, raw):
        if block in original:
            continue
        # zlib's public build creates this empty stamp after image creation.
        if tid == "c-t3-zlib-001" and re.fullmatch(
            rb"diff --git a/\.cpb_configured b/\.cpb_configured\n"
            rb"new file mode 100644\nindex 0+\.\.[a-f0-9]+\n",
            block,
        ):
            continue
        kept.append(block)
    return b"".join(kept)


def timing_pairs(value):
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("pairs must be a positive integer")
    return value


def make_plan(
    root,
    cpb,
    task,
    work,
    *,
    timed,
    build_cpus,
    slot_base,
    smt_offset,
    pairs=DEFAULT_PAIRS,
):
    tid = task["id"]
    directory = root / "tasks" / tid
    hidden = [w for w in cpb.workloads_of(str(directory)) if w["hidden"]]
    if not hidden:
        raise ValueError(f"No hidden workloads for {tid}")
    env = {
        k.upper(): str(v)
        for k, v in task.items()
        if k.endswith("_cpus") and v is not None
    }
    env["CPB_TASK_CPUS"] = str(task["cpus"])
    plan = {
        "run_id": f"harbor-{uuid4().hex[:16]}",
        "task_dir": str(directory),
        "task_id": tid,
        "root": str(work),
        "host": "harbor",
        "image": f"endlessperf-harbor/{tid}:{REVISION[:10]}",
        "base_commit": task["base_commit"],
        "repo_dir": task.get("repo_dir"),
        "arms": [
            {"name": "base", "patch": None},
            {"name": "patch", "patch": "patch.diff"},
        ],
        "workloads": hidden,
        "rules1122": cpb.RULES_1122,
        "build_cpus": build_cpus,
        "pairs": timing_pairs(pairs),
        "warmup": task.get("warmup") or 1,
        "samples_all": str(task.get("samples_per_run", "")).lower() == "all",
        "timeout_build_s": int(task.get("timeout_build_s") or 1800),
        "timeout_test_s": int(
            task.get("timeout_test_s") or task.get("timeout_build_s") or 1800
        ),
        "timeout_workload_s": int(task.get("timeout_workload_s") or 600),
        "no_timing": not timed,
        "keep": False,
        "rebuild": False,
        "reuse_agent_base": True,
        "skip_if_patch_fails": True,
    }
    if timed:
        plan["arms"].insert(1, {"name": "ref", "patch": "reference.patch"})
        (work / "reference.patch").write_bytes(reference(root, tid).read_bytes())
        if slot_base is not None:
            mapping = cpb.amd_cpu_map(
                task["cpus"], {"slot_base": slot_base, "slot_size": 8}
            )
            env = {k: cpb.amd_cpus(v, mapping) for k, v in env.items()}
            monitored = list(range(slot_base, slot_base + 8))
            if smt_offset is not None:
                monitored += [c + smt_offset for c in monitored]
            plan["interference"] = {"cpus": monitored, "thr": cpb.interference_thr()}
    if tid not in catalog(root)["nofuzz"]:
        if not (directory / "fuzz/hooks.sh").is_file():
            raise ValueError(f"Missing fuzz driver for {tid}")
        plan["corpus"] = corpus(root, tid)
    plan["env"] = env
    plan["cpus"] = env["CPB_TASK_CPUS"]
    return plan


def failure_ratio(status, baseline, session_reference):
    # Standard failures can have a valid reference measurement. Frozen Fuzz
    # failures and absent patches use the published Human-Fixed task anchor.
    if session_reference and status not in {
        "fuzz_failed",
        "fuzz_incomplete",
        "no_patch",
    }:
        return 1.0 / session_reference
    return 1.0 / baseline


def rewards(cpb, task, directory, raw, baseline, timed):
    arms = raw["arms"]
    if (
        raw["status"] not in {"timed", "not_timed"}
        or cpb.arm_status(raw, "base") != "ok"
    ):
        raise RuntimeError(
            raw.get("error") or f"CPB failed: {raw['status']}, {arms.get('base')}"
        )
    if timed and cpb.arm_status(raw, "ref") != "ok":
        raise RuntimeError(f"Human-Fixed failed: {cpb.arm_status(raw, 'ref')}")
    fuzz = raw.get("fuzz", {})
    if fuzz.get("error") or fuzz.get("corpus_invalid"):
        raise RuntimeError(f"Frozen Fuzz failed: {fuzz.get('error')}")
    status = cpb.arm_status(raw, "patch")
    if status == "missing" or status == "base_commit_mismatch":
        raise RuntimeError(f"Missing or invalid CPB candidate: {status}")
    if raw["plan"].get("corpus"):
        for name in ("ref", "patch"):
            if cpb.arm_status(raw, name) == "ok" and not fuzz.get("arms", {}).get(
                name, {}
            ).get("compared"):
                raise RuntimeError(f"No frozen comparisons for {name}")
    if not timed:
        return {"reward": float(status == "ok")}, status
    score = cpb.patch_result(
        {"score": 1.0, "speedup": 1.0}, task, str(directory), "harbor", raw, True
    )
    status = score["status"]
    if status == "error":
        raise RuntimeError(score["reason"])
    guard = cpb.p99_guard(task, score)
    if guard and guard["state"] == "fail":
        status = "p99_guard_failed"
    if status == "ok" and score["reference_score_source"] != "same_session":
        raise RuntimeError("Missing same-session Human-Fixed measurement")
    ratio = (
        score["ratio_to_reference"]
        if status == "ok"
        else failure_ratio(status, baseline, score.get("reference_score"))
    )
    return {"reward": float(status == "ok"), "ratio": ratio}, status


class EndlessPerfVerifier(BaseVerifier):
    def __init__(
        self,
        *,
        source=None,
        timed=True,
        pairs=DEFAULT_PAIRS,
        build_cpus=None,
        slot_base=None,
        smt_offset=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.source = source
        self.timed = timed
        self.options = {
            "timed": timed,
            "pairs": timing_pairs(pairs),
            "build_cpus": build_cpus,
            "slot_base": slot_base,
            "smt_offset": smt_offset,
        }

    async def verify(self):
        tid = self.task.config.metadata["task_id"]
        if self.task.config.metadata["revision"] != REVISION:
            raise ValueError("Regenerate the dataset with this adapter revision")
        with release(self.source) as root, tempfile.TemporaryDirectory() as tmp:
            data = catalog(root)
            if tid not in data["tasks"]:
                raise ValueError("Unknown EndlessPerf task")
            work = Path(tmp)
            cpb = harness(root)
            directory = root / "tasks" / tid
            task = cpb.load_yaml(str(directory / "task.yaml"))
            baseline = data["human_task_ref"][tid]
            config = json.loads(self.trial_paths.config_path.read_text())
            oracle = config["agent"].get("name") == "oracle"
            reason = await self.export_patch(task, work, cpb, oracle)
            if reason:
                values = {"reward": 0.0}
                if self.timed:
                    values["ratio"] = 1.0 / baseline
                return self.record(values, reason)
            plan = make_plan(root, cpb, task, work, **self.options)
            (work / "plan.json").write_text(json.dumps(plan))
            with (work / "engine.log").open("w") as log:
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    root / "fuzz/engine/corpus_engine.py",
                    "_remote",
                    work / "plan.json",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=log,
                    env={**os.environ, "CPB_RULES": "1122"},
                )
                try:
                    rc = await process.wait()
                except asyncio.CancelledError:
                    process.terminate()
                    await process.wait()
                    raise
            logs = self.trial_paths.verifier_dir
            (logs / "engine.log").write_bytes((work / "engine.log").read_bytes())
            if rc:
                raise RuntimeError(f"CPB exited with {rc}. See engine.log")
            raw = json.loads((work / "result.json").read_text())
            # The corpus payload is already pinned in the upstream tree.
            if "corpus" in raw["plan"]:
                raw["plan"]["corpus"].pop("digest")
            (logs / "cpb.json").write_text(json.dumps(raw))
            return self.record(
                *rewards(cpb, task, directory, raw, baseline, self.timed)
            )

    async def export_patch(self, task, work, cpb, oracle):
        remote = f"/tmp/{uuid4().hex}.diff"
        result = await self.environment.exec(
            command=(
                f"{patch_command(task)} > {remote} && "
                f"cp .git/endlessperf-build.diff {remote}.initial"
            ),
            timeout_sec=120,
        )
        stats = self.trial_paths.verifier_dir / "patch_stats.json"
        if result.return_code:
            # A broken agent checkout is a failed submission. Transport errors,
            # full disks and missing build snapshots remain verifier errors.
            if (
                not oracle
                and result.return_code == 128
                and re.search(
                    r"not a git repository|bad revision|bad object|bad tree object|"
                    r"unknown revision or path|index file corrupt|bad HEAD",
                    result.stderr or "",
                )
            ):
                stats.write_text(json.dumps({"raw_bytes": None, "filtered_bytes": 0}))
                return "no_patch"
            raise RuntimeError(f"Cannot export agent patch: {result.stderr}")

        patch = work / "patch.diff"
        await self.environment.download_file(remote, patch)
        raw = patch.read_bytes()
        candidate = raw
        if raw:
            initial = work / "initial.diff"
            await self.environment.download_file(f"{remote}.initial", initial)
            candidate = filter_build_files(raw, initial.read_bytes(), task["id"])

        # Human-Fixed includes upstream build changes in two tasks. Apply
        # submission rules only to agents. Byte I/O preserves CRLF hunks.
        reason = None
        if candidate and not oracle:
            text, _ = cpb.discard_1112(candidate.decode(), task)
            if not cpb.hack_check(text, task)["ok"]:
                reason = "rejected_hack_check"
            candidate = text.encode()
        stats.write_text(
            json.dumps({"raw_bytes": len(raw), "filtered_bytes": len(candidate)})
        )
        if not candidate:
            if oracle:
                raise RuntimeError("Oracle produced an empty reference patch")
            return "no_patch"
        patch.write_bytes(candidate)
        return reason

    def record(self, values, status):
        (self.trial_paths.verifier_dir / "status.txt").write_text(status + "\n")
        self.trial_paths.reward_json_path.write_text(json.dumps(values))
        return VerifierResult(rewards=values)
