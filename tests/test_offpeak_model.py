"""codex 夜间/周末窗口默认模型（2026-12-05：改走 auto:146codex 路由组）。"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from bridge import codex_backend as cb

BJ = ZoneInfo("Asia/Shanghai")


def _model_at(y, m, d, hour):
    fixed = datetime(y, m, d, hour, 3, tzinfo=BJ)
    with mock.patch("datetime.datetime", wraps=datetime) as dt:
        dt.now.return_value = fixed
        return cb._offpeak_model()


class OffpeakModelTest(unittest.TestCase):
    def test_workday_daytime_uses_cli_default(self):
        # 2026-12-03 周四
        self.assertEqual(_model_at(2026, 12, 3, 12), "")
        self.assertEqual(_model_at(2026, 12, 3, 9), "")

    def test_workday_nightly_uses_route_group(self):
        self.assertEqual(_model_at(2026, 12, 3, 23), "auto:146codex")
        self.assertEqual(_model_at(2026, 12, 4, 2), "auto:146codex")

    def test_weekend_extends_all_day(self):
        # 2026-12-05 周六 / 2026-12-06 周日 / 周一 08:59 仍在窗口
        for d in (5, 6):
            self.assertEqual(_model_at(2026, 12, d, 12), "auto:146codex")
        self.assertEqual(_model_at(2026, 12, 7, 8), "auto:146codex")
        self.assertEqual(_model_at(2026, 12, 7, 9), "")

    def test_grant_broken_flag_no_longer_redirects(self):
        home = Path(tempfile.mkdtemp())
        (home / ".cotyk-bridge").mkdir()
        (home / ".cotyk-bridge" / "glm_grant_broken").touch()
        with mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(_model_at(2026, 12, 5, 3), "auto:146codex")


if __name__ == "__main__":
    unittest.main()
