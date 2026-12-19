"""通用模型路由策略单测（productize v1.7.14）：不含任何私有模型/网关断言。"""

import asyncio
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from bridge import codex_backend as cb
from bridge import model_routing as mr

BJ = ZoneInfo("Asia/Shanghai")


def _at(y, m, d, hour):
    return datetime(y, m, d, hour, 0, tzinfo=BJ)


class ModelRoutingTest(unittest.TestCase):
    def test_empty_config_follows_cli_default(self):
        self.assertEqual(mr.resolve_model({}, "", _at(2026, 12, 19, 23)), "")
        self.assertEqual(cb._effective_model(""), "")
        self.assertEqual(cb._effective_model("my-model"), "my-model")

    def test_explicit_model_always_wins(self):
        cfg = {"default": "cfg-default",
               "rules": [{"timezone": "Asia/Shanghai", "days": ["sat"],
                          "start_hour": 0, "end_hour": 23, "model": "rule-model"}]}
        self.assertEqual(mr.resolve_model(cfg, "explicit-model", _at(2026, 12, 19, 12)),
                         "explicit-model")

    def test_overnight_window_and_timezone(self):
        cfg = {"default": "",
               "rules": [{"timezone": "Asia/Shanghai", "days": ["fri", "sat"],
                          "start_hour": 23, "end_hour": 9, "model": "night-model"}]}
        # 周五 22:59 不命中，23:00 命中，周六 08:59 命中，周六 09:00 不命中
        self.assertEqual(mr.resolve_model(cfg, "", _at(2026, 12, 18, 22)), "")
        self.assertEqual(mr.resolve_model(cfg, "", _at(2026, 12, 18, 23)), "night-model")
        self.assertEqual(mr.resolve_model(cfg, "", _at(2026, 12, 19, 8)), "night-model")
        self.assertEqual(mr.resolve_model(cfg, "", _at(2026, 12, 19, 9)), "")
        # UTC 周五 15:00 == 东八区周五 23:00
        utc = datetime(2026, 12, 18, 15, 0, tzinfo=ZoneInfo("UTC"))
        self.assertEqual(mr.resolve_model(cfg, "", utc), "night-model")

    def test_invalid_config_is_safe_noop(self):
        for bad in [None, "bad", {"rules": "bad"}, {"rules": [
            {"timezone": "No/Such_Zone", "days": ["mon"], "start_hour": 0, "end_hour": 9, "model": "x"},
            {"timezone": "UTC", "days": ["noday"], "start_hour": 0, "end_hour": 9, "model": "x"},
            {"timezone": "UTC", "days": ["mon"], "start_hour": 99, "end_hour": 9, "model": "x"},
        ]}]:
            self.assertEqual(mr.resolve_model(bad, "", _at(2026, 12, 21, 1)), "")

    def test_no_private_hardcode_in_module(self):
        import inspect
        src = inspect.getsource(cb) + inspect.getsource(mr)
        for forbidden in ("146codex", "freellmapi", "FREELLMAPI"):
            self.assertNotIn(forbidden, src)

    def test_model_rejected_detection_and_message(self):
        self.assertTrue(cb._is_model_rejected("Error: Model not found: foo"))
        self.assertFalse(cb._is_model_rejected("429 Too Many Requests"))
        msg = cb._model_rejected_message("foo", "Model not found")
        self.assertIn("foo", msg)
        self.assertIn("Model not found", msg)

    def test_list_models_prefers_config_then_cli(self):
        with mock.patch.object(mr, "routing_config", return_value={"default": "cfg-m"}):
            items = asyncio.run(cb.list_models())
            self.assertEqual(items[0]["model"], "cfg-m")
        with mock.patch.object(mr, "routing_config", return_value={}), \
             mock.patch.object(cb, "_cli_default_model", return_value=("cli-m", "openai")):
            items = asyncio.run(cb.list_models())
            self.assertEqual(items[0]["model"], "cli-m")
            self.assertEqual(items[0]["provider"], "openai")
        with mock.patch.object(mr, "routing_config", return_value={}), \
             mock.patch.object(cb, "_cli_default_model", return_value=("", "")):
            self.assertEqual(asyncio.run(cb.list_models()), [])


if __name__ == "__main__":
    unittest.main()
