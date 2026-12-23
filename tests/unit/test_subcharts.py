"""Tests for experimental subchart support (Phase 9)."""

from __future__ import annotations

import sys
import unittest
from io import StringIO
from pathlib import Path

FIXTURE = Path(__file__).parent.parent / "fixtures" / "subcharts"


class TestSubchartTrace(unittest.TestCase):
    """F2: the cases of the removed load_subchart_values, on the real trace."""

    def _trace(self, chart: Path, values: str | None = None) -> dict[str, dict]:
        import json
        import tempfile

        from helm_valuetrace.cli import main

        argv = [str(chart), "--no-redact", "-o", "json", "--helm-major-version", "4"]
        with tempfile.TemporaryDirectory() as tmp:
            if values is not None:
                extra = Path(tmp) / "extra.yaml"
                extra.write_text(values)
                argv += ["-f", str(extra)]
            buf_out, buf_err = StringIO(), StringIO()
            old_out, old_err = sys.stdout, sys.stderr
            sys.stdout, sys.stderr = buf_out, buf_err
            try:
                code = main(argv)
            finally:
                sys.stdout, sys.stderr = old_out, old_err
        self.assertEqual(code, 0, buf_err.getvalue())
        return {row["key"]: row for row in json.loads(buf_out.getvalue())["values"]}

    def test_finds_subchart(self) -> None:
        self.assertIn("mysubchart.image.pullPolicy", self._trace(FIXTURE))

    def test_parent_override_applied(self) -> None:
        rows = self._trace(FIXTURE, "mysubchart:\n  servicePort: 9091\n")
        self.assertEqual(rows["mysubchart.servicePort"]["value"], 9091)

    def test_global_values_propagated(self) -> None:
        rows = self._trace(FIXTURE, "global:\n  storageClass: fast\n")
        self.assertEqual(rows["mysubchart.global.storageClass"]["value"], "fast")

    def test_subchart_defaults_preserved(self) -> None:
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "parent"
            shutil.copytree(FIXTURE, chart)
            (chart / "values.yaml").write_text("replicaCount: 1\n")  # no override
            rows = self._trace(chart)
        self.assertEqual(rows["mysubchart.servicePort"]["value"], 8080)
        self.assertIs(rows["mysubchart.enabled"]["value"], False)

    def test_no_charts_dir(self) -> None:
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "parent"
            shutil.copytree(FIXTURE, chart)
            shutil.rmtree(chart / "charts")  # and no dependency declared
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: parent\nversion: 1.0.0\n")
            rows = self._trace(chart)
        self.assertFalse([key for key in rows if key.startswith("mysubchart.image")])

    def test_source_label(self) -> None:
        source = self._trace(FIXTURE)["mysubchart.image.pullPolicy"]["source"]
        self.assertIn("charts/mysubchart/values.yaml", source)


class TestCLISubcharts(unittest.TestCase):
    def _run(self, extra_args: list[str] | None = None) -> tuple[int, str, str]:
        from helm_valuetrace.cli import main

        buf_out = StringIO()
        buf_err = StringIO()
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout = buf_out
        sys.stderr = buf_err
        try:
            rc = main([str(FIXTURE), "--no-redact"] + (extra_args or []))
        finally:
            sys.stdout = old_out
            sys.stderr = old_err
        return rc, buf_out.getvalue(), buf_err.getvalue()

    def test_experimental_subcharts_exits_zero(self) -> None:
        rc, _, _ = self._run(["--experimental-subcharts"])
        self.assertEqual(rc, 0)

    def test_experimental_subcharts_prints_warning(self) -> None:
        _, _, stderr = self._run(["--experimental-subcharts"])
        self.assertIn("experimental", stderr.lower())

    def test_experimental_subcharts_reports_found_subchart(self) -> None:
        _, _, stderr = self._run(["--experimental-subcharts"])
        self.assertIn("mysubchart", stderr)

    def test_subcharts_off_by_default(self) -> None:
        _, _, stderr = self._run()
        self.assertNotIn("experimental", stderr.lower())


if __name__ == "__main__":
    unittest.main()
