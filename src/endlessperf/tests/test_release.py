import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from harbor.models.job.config import JobConfig
from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
from harbor.models.task.task import Task
from harbor.trial.network_policy import (
    add_inference_hosts,
    inference_endpoint_host,
    resolve_trial_network_plan,
)

from endlessperf.adapter import EndlessPerfAdapter
from endlessperf.aggregate import aggregate
from endlessperf.release import catalog, harness, reference, release
from endlessperf.verifier import failure_ratio, make_plan, rewards


class ReleaseTests(unittest.TestCase):
    @patch.dict(os.environ, CPB_AMD_INTERFERENCE_THR="")
    def test_full_release(self):
        source = os.getenv("ENDLESSPERF_SOURCE")
        with tempfile.TemporaryDirectory() as tmp, release(source) as root:
            output = Path(tmp) / "tasks"
            EndlessPerfAdapter(output, source).run()
            cpb = harness(root)
            data = catalog(root)
            ids = data["tasks"]
            self.assertEqual(sorted(ids), sorted(p.name for p in output.iterdir()))
            self.assertNotIn("csharp-t1-markdig-001", ids)
            self.assertEqual(len(ids), 46)
            self.assertEqual(len(data["nofuzz"]), 3)
            fixed = workloads = 0
            for tid in ids:
                with self.subTest(task=tid):
                    src, dest = root / "tasks" / tid, output / tid
                    generated = Task(dest)
                    self.assertEqual(generated.name, f"endlessperf/{tid}")
                    self.assertEqual(generated.config.agent.timeout_sec, 7200)
                    self.assertEqual(generated.config.agent.network_mode, "no-network")
                    self.assertFalse(
                        (dest / "environment/docker-compose.yaml").exists()
                    )
                    self.assertEqual(
                        (dest / "instruction.md").read_bytes(),
                        (src / "problem.md").read_bytes(),
                    )
                    patch = reference(root, tid)
                    fixed += patch.name.endswith(".human_fixed.patch")
                    self.assertEqual(
                        (dest / "solution/reference.patch").read_bytes(),
                        patch.read_bytes(),
                    )
                    env = dest / "environment"
                    self.assertTrue((env / "workloads/visible/run.sh").is_file())
                    for file in env.rglob("*"):
                        self.assertFalse(
                            cpb._agent_private(file.relative_to(env).as_posix())
                        )
                    task = cpb.load_yaml(str(src / "task.yaml"))
                    plan = make_plan(
                        root,
                        cpb,
                        task,
                        Path(tmp),
                        timed=True,
                        build_cpus=None,
                        slot_base=0,
                        smt_offset=128,
                    )
                    workloads += len(plan["workloads"])
                    self.assertEqual(plan["pairs"], 8)
                    self.assertIsNone(plan["interference"]["thr"])
                    self.assertEqual("corpus" in plan, tid not in data["nofuzz"])
                    if "corpus" in plan:
                        self.assertEqual(len(plan["corpus"]["digest"]), 4)
                    self.assertTrue(all(w["hidden"] for w in plan["workloads"]))
            self.assertEqual(fixed, 6)
            self.assertEqual(workloads, 139)

    def test_replay_published_scores(self):
        with release(os.getenv("ENDLESSPERF_SOURCE")) as root:
            data = catalog(root)
            board = json.loads((root / "results/board46.json").read_text())
            expected = {row["name"]: row["fuzz"] for row in board}
            systems = {}
            for cell in data["cells"]:
                status = "fuzz_failed" if cell["fuzz"] == "fail" else cell["st"]
                ratio = (
                    cell["r"]
                    if status == "pass"
                    else failure_ratio(
                        status, data["human_task_ref"][cell["task"]], cell["S_ref"]
                    )
                )
                # Per-task fallback references are rounded to four decimals,
                # and some published ratios are rounded to six decimals.
                rounding = 0.0000005
                if status == "fail" and cell["S_ref"] is None:
                    anchor = data["human_task_ref"][cell["task"]]
                    rounding += 1 / (anchor - 0.00005) - 1 / anchor
                self.assertAlmostEqual(ratio, cell["r_fuzz"], delta=rounding)
                systems.setdefault(cell["name"], []).append(
                    {"reward": int(status == "pass"), "ratio": ratio}
                )
            self.assertEqual(len(systems), 16)
            for name, rows in systems.items():
                self.assertAlmostEqual(
                    aggregate(rows)["endlessperf"], expected[name], delta=0.01
                )

    def test_build_context_includes_visible_workloads(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            release(os.getenv("ENDLESSPERF_SOURCE")) as root,
        ):
            cpb = harness(root)
            affected = {
                path.parent.name
                for path in (root / "tasks").glob("*/.dockerignore")
                if "workloads" in path.read_text().splitlines()
            }
            self.assertEqual(len(affected), 7)
            for tid in sorted(affected):
                with self.subTest(task=tid):
                    dest = Path(tmp) / tid
                    EndlessPerfAdapter.generate(root, cpb, tid, dest)
                    env = dest / "environment"
                    self.assertIn(
                        "COPY workloads/visible ", (env / "Dockerfile").read_text()
                    )
                    self.assertFalse((env / ".dockerignore").exists())
                    self.assertTrue((env / "workloads/visible/run.sh").is_file())
                    self.assertFalse((env / "workloads/hidden").exists())

    def test_config(self):
        config = JobConfig.model_validate(
            yaml.safe_load(Path("run_endlessperf.yaml").read_text())
        )
        self.assertEqual(config.agents[0].name, "oracle")
        self.assertEqual(config.verifier.kwargs["pairs"], 8)
        self.assertEqual(
            config.verifier.import_path, "endlessperf.verifier:EndlessPerfVerifier"
        )

    def test_standalone_verifier_rejects_unscored_tasks(self):
        script = Path("src/endlessperf/task-template/tests/test.sh").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                ["bash", "-s"],
                check=False,
                input=script.replace("/logs/verifier", tmp),
                cwd=tmp,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("run_endlessperf.yaml", result.stderr)
            self.assertEqual(list(Path(tmp).glob("reward.*")), [])

    def test_model_network_policy(self):
        job = yaml.safe_load(Path("run_endlessperf.yaml").read_text())
        job["agents"] = [{"name": "claude-code", "model_name": "anthropic/example"}]
        config = JobConfig.model_validate(job)
        template = Path("src/endlessperf/task-template/task.toml").read_text()
        task = template.format(
            tid="example", language="C", track="api", revision="test"
        )
        plan = resolve_trial_network_plan(
            TaskConfig.model_validate(tomllib.loads(task)),
            config.agents[0],
            config.environment,
            config.verifier,
            None,
            verifier_mode=VerifierEnvironmentMode.SHARED,
        )
        self.assertEqual(plan.agent_env_baseline.network_mode, "public")
        self.assertEqual(plan.agent_phase.network_mode, "no-network")
        host = inference_endpoint_host("https://model.example.org:8443/v1")
        policy = add_inference_hosts(plan.agent_phase, [host])
        self.assertEqual(policy.allowed_hosts, ["model.example.org"])

    def test_aggregate(self):
        row = {"ratio": 1, "reward": 1}
        self.assertEqual(aggregate([row] * 46)["endlessperf"], 1000)
        subset = aggregate([row, dict(row, ratio=4)], expected_tasks=2)
        self.assertEqual(subset["subset_score"], 2000)
        self.assertNotIn("endlessperf", aggregate([row] * 45 + [None]))
        self.assertNotIn("endlessperf", aggregate([{"reward": 1}] * 46))

    def test_infrastructure_error(self):
        with release(os.getenv("ENDLESSPERF_SOURCE")) as root:
            cpb = harness(root)
            raw = {
                "arms": {"base": {"status": "ok"}, "patch": {"status": "ok"}},
                "plan": {"corpus": True},
                "status": "not_timed",
            }
            with self.assertRaisesRegex(RuntimeError, "No frozen comparisons"):
                rewards(cpb, {}, root, raw, 1, False)
            raw["fuzz"] = {"error": "corpus_invalid"}
            with self.assertRaisesRegex(RuntimeError, "corpus_invalid"):
                rewards(cpb, {}, root, raw, 1, False)
