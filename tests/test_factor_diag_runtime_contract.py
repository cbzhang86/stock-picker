import contextlib
import io
import unittest

import pandas as pd

from scripts import factor_diag


def _panel(values, available=True, sample_date="2026-12-02"):
    rows = []
    for index, value in enumerate(values):
        row = {"date": sample_date, "code": f"{index:06d}", "final_score": 50.0}
        for factor in factor_diag.FACTORS:
            row[f"{factor}_raw"] = None
            row[f"{factor}_avail"] = False
        row["hot_theme_raw"] = value
        row["hot_theme_avail"] = available
        rows.append(row)
    return pd.DataFrame(rows)


class TestFactorDiagRuntimeContract(unittest.TestCase):
    def _distinction(self, panel):
        with contextlib.redirect_stdout(io.StringIO()):
            return factor_diag.diag_distinction(panel)

    def test_unavailable_neutral_placeholders_are_not_constant_data(self):
        window, recent = self._distinction(_panel([50.0] * 12, available=False))
        self.assertFalse(window)
        self.assertFalse(recent)

    def test_dominant_neutral_value_with_real_dispersion_is_not_constant(self):
        values = [50.0] * 7 + [51.0, 52.0, 53.0, 54.0, 55.0]
        window, recent = self._distinction(_panel(values, available=True))
        self.assertFalse(window)
        self.assertFalse(recent)

    def test_true_available_constant_is_detected(self):
        window, recent = self._distinction(_panel([50.0] * 12, available=True))
        self.assertTrue(window)
        self.assertTrue(recent)

    def test_sample_freshness_uses_trading_days(self):
        panel = _panel([50.0] * 12, sample_date="2026-11-10")
        result = factor_diag.sample_freshness(panel, as_of="2026-12-03")
        self.assertFalse(result["fresh"])
        self.assertGreater(result["age_trading_days"], 5)


if __name__ == "__main__":
    unittest.main()
