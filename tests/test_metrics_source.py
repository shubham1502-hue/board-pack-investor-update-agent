import codecs
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPResponse
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from board_pack_agent.cli import main
from board_pack_agent.reporting import write_outputs


CSV = codecs.BOM_UTF8 + (
    "month,mrr,churn_rate,cac,burn,runway_months,activation_rate,pipeline,notes\r\n"
    '2026-01,1000,4,10,200,8,49,4000,"Café, test"\r\n'
    '2026-02,1250,3,11,180,9,55,5000,"Line one\r\nLine two"\r\n'
).encode("utf-8")
URL = "https://fixture.example.invalid/metrics.csv"
PARTIAL_ROW = CSV.split(b"2026-02", 1)[0] + b"2026-02,1250"


def http_response(body, *, status="200 OK", content_length=None, content_range=None):
    length = len(body) if content_length is None else content_length
    headers = f"HTTP/1.1 {status}\r\nContent-Length: {length}\r\n"
    if content_range is not None:
        headers += f"Content-Range: {content_range}\r\n"
    socket = Mock()
    socket.makefile.return_value = BytesIO(headers.encode("ascii") + b"\r\n" + body)
    response = HTTPResponse(socket)
    response.begin()
    return response


class MetricsSourceTests(unittest.TestCase):
    def run_cli(self, root, source, output):
        stdout = StringIO()
        if "--metrics-url" in source and "--expected-start" not in source:
            source = [*source, "--expected-start", "2026-01", "--expected-end", "2026-02"]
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
            with patch("urllib.request.urlopen", return_value=http_response(CSV)) as fetch:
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
                payload = http_response(response) if isinstance(response, bytes) else None
                with patch("urllib.request.urlopen", return_value=payload, side_effect=failure):
                    status, message = self.run_cli(root, ["--metrics-url", URL], root / "output")
                self.assertEqual(status, 1)
                self.assertIn(expected, message)
                self.assertFalse((root / "output").exists())

    def assert_rejected_without_writing(self, response, expected):
        for existing in (False, True):
            with self.subTest(existing_report=existing), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                output = root / "output"
                if existing:
                    source = root / "metrics.csv"
                    source.write_bytes(CSV)
                    status, message = self.run_cli(root, ["--metrics", str(source)], output)
                    self.assertEqual(status, 0, message)
                before = {
                    path.relative_to(output): path.read_bytes()
                    for path in output.rglob("*")
                    if path.is_file()
                }
                with (
                    patch("urllib.request.urlopen", return_value=response()),
                    patch("board_pack_agent.cli.write_outputs", wraps=write_outputs) as write_report,
                ):
                    status, message = self.run_cli(root, ["--metrics-url", URL], output)
                write_report.assert_not_called()
                after = {
                    path.relative_to(output): path.read_bytes()
                    for path in output.rglob("*")
                    if path.is_file()
                }
                self.assertEqual(output.exists(), existing)
                self.assertEqual(after, before)
                self.assertEqual(status, 1, message)
                self.assertIn(expected, message)

    def test_truncated_http_body_with_an_apparently_complete_table(self):
        self.assert_rejected_without_writing(
            lambda: http_response(CSV, content_length=len(CSV) + 20),
            "Could not download",
        )

    def test_http_partial_content_with_an_apparently_complete_table(self):
        self.assert_rejected_without_writing(
            lambda: http_response(
                CSV, status="206 Partial Content",
                content_range=f"bytes 0-{len(CSV) - 1}/{len(CSV) + 20}",
            ),
            "partial HTTP response",
        )

    def test_published_rows_must_include_nonblank_required_fields(self):
        missing_fields = "activation_rate, burn, cac, churn_rate, pipeline, runway_months"
        self.assert_rejected_without_writing(
            lambda: http_response(PARTIAL_ROW), missing_fields,
        )
        blank_month = CSV.replace(b"2026-02,1250", b" ,1250", 1)
        self.assert_rejected_without_writing(
            lambda: http_response(blank_month), "Missing required values",
        )
        blank_metric = CSV.replace(b"1250,3,11", b"1250, ,11", 1)
        self.assert_rejected_without_writing(
            lambda: http_response(blank_metric), "churn_rate",
        )

    def test_truncated_quoted_field_with_an_apparently_complete_row(self):
        payload = CSV.rsplit(b'"', 1)[0]
        self.assert_rejected_without_writing(
            lambda: http_response(payload), "could not be parsed",
        )

    def test_published_accepts_zero_metrics_and_a_missing_optional_note(self):
        payload = CSV.split(b"2026-02", 1)[0] + b"2026-02,1250,0,0,0,0,0,0"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "output"
            with patch("urllib.request.urlopen", return_value=http_response(payload)):
                status, message = self.run_cli(root, ["--metrics-url", URL], output)
            self.assertEqual(status, 0, message)
            data = json.loads((output / "analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(data["metrics"][-1]["churn_rate"], 0)
            self.assertEqual(data["metrics"][-1]["notes"], "")

    def test_local_short_row_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "partial.csv"
            source.write_bytes(PARTIAL_ROW)
            status, message = self.run_cli(root, ["--metrics", str(source)], root / "output")
            self.assertEqual(status, 1, message)
            self.assertIn("Missing required values", message)
            self.assertFalse((root / "output").exists())

    def test_gap_or_duplicate_month_rejected(self):
        for month in (b"2026-03", b"2026-01", b"2026-00"):
            data = CSV.replace(b"2026-02,1250", month + b",1250")
            self.assert_rejected_without_writing(lambda: http_response(data),
                "Months must use" if month.endswith(b"00") else "consecutive")

    def test_wrong_expected_window_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("urllib.request.urlopen", return_value=http_response(CSV)):
                status, message = self.run_cli(root, ["--metrics-url", URL,
                    "--expected-start", "2026-01", "--expected-end", "2026-03"], root / "output")
            self.assertEqual(status, 1, message)
            self.assertIn("expected reporting window", message)
            self.assertFalse((root / "output").exists())

    def test_nonfinite_values_rejected(self):
        self.assert_rejected_without_writing(
            lambda: http_response(CSV.replace(b"2026-02,1250", b"2026-02,nan")),
            "finite and nonnegative")

    def test_placeholder_or_malformed_number_rejected(self):
        for value in (b"$", b"%", b"1$250", b"-1"):
            self.assert_rejected_without_writing(
                lambda: http_response(CSV.replace(b"2026-02,1250", b"2026-02," + value)),
                "finite and nonnegative")

    def test_zero_baseline_is_undefined(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = CSV.replace(b"2026-01,1000", b"2026-01,0")
            with patch("urllib.request.urlopen", return_value=http_response(data)):
                status, message = self.run_cli(root, ["--metrics-url", URL], root / "output")
            self.assertEqual(status, 0, message)
            result = json.loads((root / "output" / "analysis.json").read_text())
            self.assertIsNone(result["analysis"]["computed_metrics"]["mrr_growth_pct"])

    def test_published_requires_window_before_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("urllib.request.urlopen") as fetch:
                status = main(["--metrics-url", URL, "--provider", "mock", "--out", str(root / "out")])
            self.assertEqual(status, 1)
            fetch.assert_not_called()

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
