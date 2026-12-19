import importlib.util
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_steam_game_status" / "replay_captions.py"
SPEC = importlib.util.spec_from_file_location("replay_captions_test_module", MODULE_PATH)
assert SPEC and SPEC.loader
captions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(captions)
TICK = chr(96)


class TestReplayCaptions(unittest.TestCase):
    def test_parses_only_captions_for_requested_year(self):
        source = (
            "var e=" + TICK + "schinese" + TICK + ",a=" + TICK + "分秒必争。" + TICK
            + ",b=" + TICK + "另一段文字" + TICK + ",x={"
            "steamrewind2026_gametext_appid_4115450:a,"
            "steamrewind2026_gametext_appid_123:b,"
            "steamrewind2025_gametext_appid_456:a};"
        )
        self.assertEqual(
            captions.parse_captions(source, 2026),
            {4115450: "分秒必争。", 123: "另一段文字"},
        )

    def test_ignores_non_schinese_and_invalid_app_ids_or_years(self):
        source = (
            "var e=" + TICK + "english" + TICK + ",a=" + TICK + "Caption" + TICK + ",x={"
            "steamrewind2026_gametext_appid_1:a,"
            "steamrewind2026_gametext_appid_0:a,"
            "steamrewind2026_gametext_appid_nope:a,"
            "steamrewind2027_gametext_appid_2:a};"
        )
        self.assertEqual(captions.parse_captions(source, 2026), {})

    def test_does_not_return_templates_html_or_unresolved_references(self):
        template = "Hello $" + "{name}"
        source = (
            "var e=" + TICK + "schinese" + TICK + ",a=" + TICK + "Plain" + TICK
            + ",b=" + TICK + "<b>markup</b>" + TICK + ",c=" + TICK + template + TICK + ",x={"
            "steamrewind2026_gametext_appid_1:a,"
            "steamrewind2026_gametext_appid_2:b,"
            "steamrewind2026_gametext_appid_3:c,"
            "steamrewind2026_gametext_appid_4:missing};"
        )
        self.assertEqual(captions.parse_captions(source, 2026), {1: "Plain"})

    def test_language_files_returns_deduplicated_simple_js_names_only(self):
        def dynamic_import(path):
            return "q.schinese=()=>k(()=>import(" + TICK + "./" + path + TICK + "),[],import.meta.url);"

        bundle = "".join([
            dynamic_import("DrdrlM9d.js"),
            dynamic_import("Other_File-2.js"),
            dynamic_import("DrdrlM9d.js"),
            dynamic_import("nested/Unsafe.js"),
            dynamic_import("../Unsafe.js"),
            "v.schinese=()=>k(()=>import(" + TICK + "https://evil.example/Remote.js" + TICK + "),[],import.meta.url);",
            dynamic_import("asset.css"),
            "q.english=()=>k(()=>import(" + TICK + "./English.js" + TICK + "),[],import.meta.url);",
        ])
        self.assertEqual(
            captions.language_files(bundle),
            ["DrdrlM9d.js", "Other_File-2.js"],
        )


if __name__ == "__main__":
    unittest.main()
