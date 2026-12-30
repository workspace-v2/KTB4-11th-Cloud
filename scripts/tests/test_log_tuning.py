import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / 'log_tuning/analyze.py'
SPEC = importlib.util.spec_from_file_location('tuning_analyzer', PATH)
analyzer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analyzer)


class StudySelectionTests(unittest.TestCase):
    def runs(self):
        return [dict(run_id=str(i), variant='baseline' if i < 3 else 'tuned',
                     wall_load_end_to_pause_seconds=10.1, full_verify_seconds=10) for i in range(6)]

    def test_clock_consistent_study_needs_no_replacement_file(self):
        runs = self.runs()
        self.assertEqual(analyzer.select_eligible(runs), runs)

    def test_one_preregistered_anomaly_keeps_three_per_variant(self):
        runs = self.runs()
        runs[0]['wall_load_end_to_pause_seconds'] = 40
        runs.append(dict(runs[1], run_id='replacement'))
        plan = dict(excluded_run='0', replacement_run='replacement', selected_before_execution=True)
        selected = analyzer.select_eligible(runs, plan)
        self.assertEqual(len(selected), 6)
        self.assertNotIn(runs[0], selected)

    def test_anomaly_or_incomplete_study_cannot_certify_comparison(self):
        runs = self.runs()
        runs[0]['wall_load_end_to_pause_seconds'] = 40
        for data in (runs, runs[:-1], runs + runs[:1]):
            with self.assertRaises(ValueError):
                analyzer.select_eligible(data)

    def test_healthy_or_wrong_variant_replacement_is_rejected(self):
        runs = self.runs()
        runs.append(dict(runs[3], run_id='replacement'))
        plan = dict(excluded_run='0', replacement_run='replacement', selected_before_execution=True)
        with self.assertRaises(ValueError):
            analyzer.select_eligible(runs, plan)
        runs[-1]['variant'] = 'baseline'
        with self.assertRaises(ValueError):
            analyzer.select_eligible(runs, plan)


if __name__ == '__main__':
    unittest.main()
