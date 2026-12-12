import codecs
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from board_pack_agent.cli import main


CSV = codecs.BOM_UTF8 + (
    "month,mrr,churn_rate,cac,burn,runway_months,activation_rate,pipeline,notes\r\n"
    '2026-01,1000,4,10,200,8,49,4000,"Café, test"\r\n'
    '2026-02,1250,3,11,180,9,55,5000,"Line one\r\nLine two"\r\n'
).encode("utf-8")
URL = "https://fixture.example.invalid/metrics.csv"


class MetricsSourceTests(unittest.TestCase):
    def run_cli(self, root, source, output):
        stdout = StringIO()
        with redirect_stdout(stdout):
            status = main([
                "run", *source, "--provider", "mock", "--out", str(output),
                "--env-file", str(root / "no-env"),
            ])
        return status, stdout.getvalue()

    def test_published_csv_matches_local_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "metrics.csv"
            source.write_bytes(CSV)
            with patch("urllib.request.urlopen", return_value=BytesIO(CSV)) as fetch:
                status, message = self.run_cli(root, ["--metrics", str(source)], root / "local")
                self.assertEqual(status, 0, message)
                fetch.assert_not_called()
                status, message = self.run_cli(root, ["--metrics-url", URL], root / "remote")
                self.assertEqual(status, 0, message)
                fetch.assert_called_once_with(URL, timeout=15)
            local = json.loads((root / "local" / "analysis.json").read_text(encoding="utf-8"))
            remote = json.loads((root / "remote" / "analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(remote, local)
            self.assertEqual([row["month"] for row in remote["metrics"]], ["2026-01", "2026-02"])
            self.assertEqual(remote["metrics"][0]["notes"], "Café, test")
            self.assertEqual(remote["metrics"][1]["notes"], "Line one\r\nLine two")
            analysis = remote["analysis"]
            self.assertEqual(analysis["latest_month"], "2026-02")
            self.assertEqual(analysis["latest_metrics"]["mrr"], 1250)
            self.assertEqual(analysis["computed_metrics"]["mrr_growth_pct"], 25)
            self.assertEqual(
                (root / "remote" / "board_pack.md").read_text(encoding="utf-8"),
                (root / "local" / "board_pack.md").read_text(encoding="utf-8"),
            )

    def test_http_failure_is_reported_without_a_partial_report_or_raw_url(self):
        url = URL + "?token=fixture-not-for-output"
        error = HTTPError(url, 403, "fixture-not-for-output", None, BytesIO(b""))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("urllib.request.urlopen", side_effect=error):
                status, message = self.run_cli(root, ["--metrics-url", url], root / "output")
            self.assertEqual(status, 1)
            self.assertIn("HTTP 403", message)
            self.assertNotIn("fixture-not-for-output", message)
            self.assertFalse((root / "output").exists())

    def test_invalid_or_unavailable_responses_produce_no_report(self):
        cases = (
            (TimeoutError("fixture-not-for-output"), "Could not download"),
            (b"<html>sign in</html>", "Missing required columns"),
            (CSV.splitlines(keepends=True)[0], "at least two months"),
            (b"\xff", "UTF-8"),
        )
        for response, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                failure = response if isinstance(response, Exception) else None
                payload = BytesIO(response) if isinstance(response, bytes) else None
                with patch("urllib.request.urlopen", return_value=payload, side_effect=failure):
                    status, message = self.run_cli(root, ["--metrics-url", URL], root / "output")
                self.assertEqual(status, 1)
                self.assertIn(expected, message)
                self.assertFalse((root / "output").exists())

    def test_requires_exactly_one_source(self):
        for args in ([], ["--metrics", "fixture.csv", "--metrics-url", URL]):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                main(args)
            self.assertEqual(error.exception.code, 2)

    def test_rejects_non_web_url_before_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("urllib.request.urlopen") as fetch:
                status, message = self.run_cli(
                    root, ["--metrics-url", "file:///fictional-fixture.csv"], root / "output"
                )
            self.assertEqual(status, 1)
            self.assertIn("HTTP or HTTPS", message)
            fetch.assert_not_called()
