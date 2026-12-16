from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from board_pack_agent.llm import MockProvider, extract_json_object
from board_pack_agent.metrics import analyze_metrics, load_metrics
from board_pack_agent.pipeline import run_analysis
from board_pack_agent.reporting import write_outputs


class PipelineTests(unittest.TestCase):
    def test_extract_json_from_markdown_fence(self) -> None:
        parsed = extract_json_object('```json\n{"executive_summary": "Good month"}\n```')
        self.assertEqual(parsed["executive_summary"], "Good month")

    def test_declines_are_not_narrated_as_improvements(self) -> None:
        rows = load_metrics(ROOT / "examples" / "startup_metrics.csv")
        rows[-1] = replace(rows[-1], mrr=1_000_000, activation_rate=25, churn_rate=7, cac=20_000)
        summary = MockProvider().synthesize(rows, analyze_metrics(rows), "")
        for text in (summary.executive_summary, summary.investor_update):
            self.assertIn("-43.8%", text)
            self.assertIn("-26.0 pp", text)
            self.assertIn("+3.4 pp", text)
            for phrase in ("stronger growth", "improved", "Warm intros"):
                self.assertNotIn(phrase, text)
        self.assertTrue(any("CAC increased" in line for line in summary.what_changed))

    def test_flat_and_undefined_movements(self) -> None:
        rows = load_metrics(ROOT / "examples" / "startup_metrics.csv")
        rows[-2] = replace(rows[-2], mrr=0, activation_rate=rows[-1].activation_rate)
        summary = MockProvider().synthesize(rows, analyze_metrics(rows), "")
        self.assertIn("N/A", summary.executive_summary)
        self.assertIn("+0.0 pp", summary.investor_update)
        self.assertNotIn("Activation improved", summary.investor_update)

    def test_run_analysis_and_write_outputs(self) -> None:
        rows, snapshot, narrative, context = run_analysis(
            metrics_path=ROOT / "examples" / "startup_metrics.csv",
            context_path=ROOT / "examples" / "company_context.md",
            provider=MockProvider(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            write_outputs(rows, snapshot, narrative, context, out_dir)
            self.assertTrue((out_dir / "board_pack.md").exists())
            self.assertTrue((out_dir / "investor_update.md").exists())
            self.assertTrue((out_dir / "board_report.html").exists())
            self.assertTrue((out_dir / "charts" / "mrr.svg").exists())


if __name__ == "__main__":
    unittest.main()

