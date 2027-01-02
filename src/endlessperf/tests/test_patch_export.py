import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from endlessperf.adapter import TEMPLATE
from endlessperf.verifier import (
    REVISION,
    EndlessPerfVerifier,
    filter_build_files,
    make_plan,
    patch_command,
)


class PatchExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        (self.repo / "adler32.c").write_text("int value = 0;\n")
        self.git("add", "adler32.c")
        self.git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@local",
            "commit",
            "-qm",
            "base",
        )
        self.base = self.git("rev-parse", "HEAD").decode().strip()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo)

    def export(self, tid, initial=b""):
        command = patch_command({"id": tid, "base_commit": self.base})
        raw = subprocess.check_output(["sh", "-c", command], cwd=self.repo)
        return filter_build_files(raw, initial, tid)

    def test_image_artifacts_are_filtered_by_path_and_content(self):
        generated = self.repo / "generated config.txt"
        generated.write_bytes(b"from the image\n")
        dockerfile = (TEMPLATE / "environment/Dockerfile").read_text()
        snapshot = dockerfile.split("{link}")[-1].split("RUN ", 1)[1]
        subprocess.run(["sh", "-c", snapshot], cwd=self.repo, check=True)
        initial = (self.repo / ".git/endlessperf-build.diff").read_bytes()
        self.assertIn(b"generated config.txt", initial)
        self.assertEqual(self.git("ls-files", "--", generated.name), b"")
        self.assertEqual(self.export("other", initial), b"")
        self.git("reset", "-q", "HEAD")
        self.git("clean", "-fdx")
        self.assertEqual(
            (self.repo / ".git/endlessperf-build.diff").read_bytes(), initial
        )
        self.assertEqual(self.export("other", initial), b"")
        (self.repo / "new.c").write_bytes(b"from the image\n")
        generated.write_bytes(b"changed by agent\n")
        self.git("add", ".")
        self.git(
            "-c", "user.name=test", "-c", "user.email=t@local", "commit", "-qm", "edit"
        )
        changed = self.export("other", initial)
        self.assertIn(b"+changed by agent", changed)
        self.assertIn(b"b/new.c", changed)

    def test_zlib_patch_unchanged_after_build(self):
        (self.repo / "adler32.c").write_text("int value = 1;\n")
        (self.repo / "new.c").write_text("int helper;\n")
        before = self.export("c-t3-zlib-001")
        self.assertIn(b"+int value = 1;", before)
        self.assertIn(b"+int helper;", before)

        (self.repo / ".cpb_configured").touch()
        self.assertEqual(self.export("c-t3-zlib-001"), before)
        self.git("add", ".cpb_configured")
        self.assertEqual(self.export("c-t3-zlib-001"), before)
        (self.repo / ".cpb_configured").write_bytes(b"agent edit\n")
        self.assertIn(b"+agent edit", self.export("c-t3-zlib-001"))

    def test_exclusion_is_specific_to_zlib_root(self):
        (self.repo / ".cpb_configured").touch()
        (self.repo / "subdir").mkdir()
        (self.repo / "subdir/.cpb_configured").touch()
        self.assertIn(b"b/subdir/.cpb_configured", self.export("c-t3-zlib-001"))
        self.assertIn(b"b/.cpb_configured", self.export("c-t1-cjson-001"))


class VerifierExportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.paths = SimpleNamespace(
            config_path=self.work / "config.json",
            verifier_dir=self.work,
            reward_json_path=self.work / "reward.json",
        )
        self.paths.config_path.write_text('{"agent":{"name":"nop"}}')
        self.env = AsyncMock()
        self.env.exec.return_value = SimpleNamespace(return_code=0, stderr="")
        self.env.download_file.side_effect = lambda src, dst: dst.write_bytes(b"")
        metadata = {"task_id": "sample", "revision": REVISION}
        self.args = {
            "task": SimpleNamespace(config=SimpleNamespace(metadata=metadata)),
            "environment": self.env,
            "trial_paths": self.paths,
        }
        self.task = {"id": "sample", "base_commit": "HEAD", "cpus": "0"}
        self.cpb = Mock()
        self.cpb.load_yaml.return_value = self.task
        self.cpb.workloads_of.return_value = [{"hidden": True}]
        data = {
            "tasks": ["sample"],
            "human_task_ref": {"sample": 4},
            "nofuzz": ["sample"],
        }
        self.enterContext(patch("endlessperf.verifier.catalog", return_value=data))
        self.enterContext(patch("endlessperf.verifier.harness", return_value=self.cpb))
        self.enterContext(
            patch("endlessperf.verifier.release", return_value=nullcontext(self.work))
        )

    async def test_timed_nop_uses_published_anchor(self):
        result = await EndlessPerfVerifier(**self.args).verify()
        self.assertEqual(result.rewards, {"reward": 0.0, "ratio": 0.25})
        self.assertEqual((self.work / "status.txt").read_text().strip(), "no_patch")
        self.assertEqual(
            json.loads((self.work / "patch_stats.json").read_text()),
            {"raw_bytes": 0, "filtered_bytes": 0},
        )
        self.cpb.hack_check.assert_not_called()

    async def test_untimed_build_only_patch(self):
        raw = b"diff --git a/a b/a\nnew file mode 100644\nindex 0000000..e69de29\n"
        self.env.download_file.side_effect = lambda src, dst: dst.write_bytes(raw)
        result = await EndlessPerfVerifier(timed=False, **self.args).verify()
        self.assertEqual(result.rewards, {"reward": 0.0})
        self.assertEqual(
            json.loads((self.work / "patch_stats.json").read_text()),
            {"raw_bytes": len(raw), "filtered_bytes": 0},
        )

    async def test_broken_git_is_no_patch_except_for_oracle(self):
        self.env.exec.return_value = SimpleNamespace(
            return_code=128, stderr="fatal: not a git repository"
        )
        verifier = EndlessPerfVerifier(**self.args)
        result = await verifier.verify()
        self.assertEqual(result.rewards, {"reward": 0.0, "ratio": 0.25})
        with self.assertRaisesRegex(RuntimeError, "not a git repository"):
            await verifier.export_patch(self.task, self.work, self.cpb, oracle=True)

    async def test_disk_error_stays_an_infrastructure_error(self):
        self.env.exec.return_value = SimpleNamespace(
            return_code=128, stderr="fatal: cannot write index: No space left on device"
        )
        with self.assertRaisesRegex(RuntimeError, "No space"):
            await EndlessPerfVerifier(**self.args).verify()
        self.assertFalse(self.paths.reward_json_path.exists())

    async def test_crlf_preserved_through_submission_checks(self):
        repo = self.work / "crlf"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo)

        git("init", "-q")
        git("config", "core.autocrlf", "false")
        source = repo / "file.cs"
        source.write_bytes(b"old\r\n")
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=t@local", "commit", "-qm", "base")
        source.write_bytes(b"new\r\n")
        raw = git("diff", "--binary", "HEAD")
        git("restore", "file.cs")
        self.env.download_file.side_effect = lambda src, dst: dst.write_bytes(
            b"" if src.endswith(".initial") else raw
        )
        self.cpb.discard_1112.side_effect = lambda text, task: (text, [])
        self.cpb.hack_check.return_value = {"ok": True}
        verifier = EndlessPerfVerifier(**self.args)
        await verifier.export_patch(self.task, self.work, self.cpb, oracle=False)
        self.assertEqual((self.work / "patch.diff").read_bytes(), raw)
        git("apply", "--whitespace=nowarn", str(self.work / "patch.diff"))
        self.assertEqual(source.read_bytes(), b"new\r\n")

    def test_pairs_are_positive_and_explicit(self):
        for options, expected in [({}, 8), ({"pairs": 4}, 4)]:
            verifier = EndlessPerfVerifier(**self.args, timed=False, **options)
            plan = make_plan(
                self.work, self.cpb, self.task, self.work, **verifier.options
            )
            self.assertEqual(plan["pairs"], expected)
        for invalid in (0, -1, 1.5, True, "8"):
            with self.assertRaisesRegex(ValueError, "pairs"):
                EndlessPerfVerifier(**self.args, pairs=invalid)
