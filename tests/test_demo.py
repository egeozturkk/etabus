"""Hayali şehir denemesi uçtan uca çalışır; etiket ve tahmin zinciri makul sonuç verir (sentetik veri)."""
import contextlib
import io
import os
import re
import tempfile
import unittest
from unittest import mock

from demo import __main__ as demo


class DemoTest(unittest.TestCase):
    def test_runs_end_to_end(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(demo, "ROOT", os.path.join(tmp, "demo")), \
                contextlib.redirect_stdout(out):
            demo.main(["--at", "08:30"])
        text = out.getvalue()
        self.assertIn("SYNTHETIC", text)
        found, right = map(int, re.search(r"Line found for (\d+)% .*?; (\d+)% of those", text).groups())
        self.assertGreater(found, 80)
        self.assertGreater(right, 95)
        rows = re.findall(r"^ +\d+-\s?\d+ min +([\d.]+) +([\d.]+) +[\d,]+$", text, re.M)
        self.assertEqual(len(rows), 4)
        for simple, ours in rows:
            self.assertLess(float(ours), float(simple))

    def test_rejects_bad_time(self):
        for at in ("05:00", "8", "08:75"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                demo.main(["--at", at])


if __name__ == "__main__":
    unittest.main()
