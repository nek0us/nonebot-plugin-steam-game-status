import importlib.util
from pathlib import Path
import sys
import types
import warnings
import unittest
from unittest.mock import patch


CONFIG_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "config.py"


def load_config(values):
    nonebot = types.ModuleType("nonebot")
    nonebot.__path__ = []
    nonebot.get_plugin_config = lambda config_type: config_type(**values)
    nonebot.get_driver = lambda: types.SimpleNamespace(
        config=types.SimpleNamespace(nickname=["test-bot"])
    )
    nonebot_log = types.ModuleType("nonebot.log")
    nonebot_log.logger = types.SimpleNamespace(
        success=lambda *args, **kwargs: None,
        info=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        exception=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
    )
    module_name = f"test_config_{id(values)}"
    spec = importlib.util.spec_from_file_location(module_name, CONFIG_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"nonebot": nonebot, "nonebot.log": nonebot_log}):
        # Config currently uses Pydantic v1-style validators; silence only their
        # import-time deprecation notices without changing the existing validators.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            spec.loader.exec_module(module)
    return module


class TestHighResolutionConfig(unittest.TestCase):
    def test_defaults_to_false(self):
        self.assertFalse(load_config({}).config_steam.steam_card_high_resolution)

    def test_parses_true_and_false_environment_strings(self):
        self.assertTrue(load_config({"steam_card_high_resolution": "true"}).config_steam.steam_card_high_resolution)
        self.assertFalse(load_config({"steam_card_high_resolution": "false"}).config_steam.steam_card_high_resolution)


if __name__ == "__main__":
    unittest.main()
