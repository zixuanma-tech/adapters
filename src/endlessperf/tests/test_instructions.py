import tempfile
import unittest
from pathlib import Path

from endlessperf.adapter import EndlessPerfAdapter


class InstructionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.adapter = EndlessPerfAdapter(root / "tasks", instructions_dir=root)
        self.prompt = root / "example" / "instruction.md"
        self.prompt.parent.mkdir()
        self.target = root / "instruction.md"
        self.target.write_bytes(b"# Example\nOptimize this function.\n")

    def test_rendered_prompt_keeps_exact_bytes(self):
        prompt = b"Budget: 100 turns\r\n# Example\r\nOptimize this function.\r\n{end}"
        self.prompt.write_bytes(prompt)
        self.adapter._apply_instruction("example", self.target)
        self.assertEqual(self.target.read_bytes(), prompt)

    def test_wrong_task(self):
        self.prompt.write_bytes(b"Optimize another function.")
        with self.assertRaisesRegex(ValueError, "example.*problem.md"):
            self.adapter._apply_instruction("example", self.target)

    def test_missing_prompt(self):
        with self.assertRaises(FileNotFoundError):
            self.adapter._apply_instruction("example", self.target)
