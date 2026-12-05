"""Checks for plain-text page creation and non-destructive editing."""
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine_fixture import isolated_engine
from runtime import ContainerRuntime
from site_page import PageChanged, legacy_starter, page_fields, render_page, revision


class PageEditorTest(unittest.TestCase):
    def test_recognizes_only_unchanged_page_formats(self):
        fields = {"title": "春 & 秋", "body": "一行目\n<b>二行目</b>"}
        source = render_page(fields)
        self.assertIn("&lt;b&gt;", source)
        self.assertEqual(page_fields(source), fields)
        self.assertIsNone(page_fields(source.replace("</main>", "<footer>Hello</footer></main>")))
        self.assertIsNone(page_fields("<h1>Imported site</h1>"))
        self.assertEqual(page_fields(legacy_starter("Nginx Web Server"))["title"], "Nginx Web Server")
        with self.assertRaises(ValueError):
            render_page({"title": "  ", "body": ""})

    @isolated_engine()
    def test_retry_edit_conflict_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = ContainerRuntime(Path(tmp), reserved_ports=[8085])
            fields = {"title": "掲示板", "body": "最初の案内"}
            token = "1" * 32
            app = runtime.create_page(fields, token)
            self.assertNotEqual(app["port"], 8085)
            name = app["name"]
            self.assertEqual(runtime.create_page(fields, token)["name"], name)
            self.assertEqual(len(runtime.list_apps()), 1)
            original = revision(runtime.get_site_html(name))
            edit = {"title": "お知らせ", "body": "新しい案内"}
            runtime.save_site_html(name, render_page(edit), expected_revision=original, page_title=edit["title"])
            with self.assertRaises(PageChanged):
                runtime.save_site_html(name, "older draft", expected_revision=original)
            with self.assertRaises(PageChanged):
                runtime.create_page(fields, token)
            reopened = ContainerRuntime(Path(tmp))
            self.assertEqual(page_fields(reopened.get_site_html(name)), edit)
            self.assertEqual(reopened.list_apps()[0]["display_name"], edit["title"])


if __name__ == "__main__":
    unittest.main()
