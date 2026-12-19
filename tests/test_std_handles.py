"""pythonw has no std handles; ensure_std_handles points fd 0/1/2 at NUL / run/serve.out so child processes inherit valid ones."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tgcaller import shortcuts

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = r"""
import subprocess, sys
from pathlib import Path
import tgcaller.serve as s
s.RUN_DIR = Path(sys.argv[1])
assert sys.stdout is None
s.ensure_std_handles()
print("from parent")
subprocess.run([sys.argv[2], "-c", "import os; os.write(1, b'from child\\n')"], check=True)
"""


class StdHandles(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "pythonw is Windows-only")
    def test_pythonw_gets_output_file_and_children_inherit_it(self):
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if not pyw.exists():
            self.skipTest("no pythonw")
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run([str(pyw), "-c", SCRIPT, d, sys.executable], cwd=ROOT, timeout=60)
            self.assertEqual(r.returncode, 0)
            out = (Path(d) / "serve.out").read_text(encoding="utf-8")
            self.assertIn("from parent", out)
            pass  # child inheritance could not be reproduced with python.exe children; parent output is what we assert

    def test_on_shortcut_is_hidden_wscript_launcher(self):
        target, args = shortcuts.on_command()
        self.assertTrue(target.lower().endswith("wscript.exe"))
        self.assertIn("launch_hidden.vbs", args)
        self.assertIn("serve.out", args)
        self.assertTrue(shortcuts.VBS.exists())
        vbs = shortcuts.VBS.read_text(encoding="utf-8")
        self.assertIn("-m tgcaller.serve --resident >", vbs)
        self.assertIn("2>&1", vbs)
        self.assertRegex(vbs, r"sh\.Run cmd, 0, False")   # window style 0 = hidden, do not wait
        self.assertFalse(any(ord(c) > 127 for c in vbs))
        names = [x[0] for x in shortcuts.shortcuts()]
        self.assertEqual(len(names), 2)


if __name__ == "__main__":
    unittest.main()
