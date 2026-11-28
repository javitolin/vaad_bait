import ast
import json
import os
import re
import unittest

import jinja2
from jinja2 import nodes

import control
import i18n
import ledger

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
HEBREW = re.compile("[֐-׿]")
# Stay Hebrew in PDFs; pages pass them through _().
LABELS = {*ledger.METHOD_HE.values(), *ledger.METHOD_SHORT.values(), *ledger.MONTHS_HE, *control.ROLES_HE.values()}


def is_gettext(call) -> bool:
    return isinstance(call.node, nodes.Name) and call.node.name == "_" and bool(call.args) \
        and isinstance(call.args[0], nodes.Const)


def templates() -> tuple[set[str], list[str]]:
    """Every text the templates translate, and any Hebrew they show without translating."""
    used, loose = set(), []
    folder = os.path.join(APP, "templates")
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            tree = jinja2.Environment().parse(f.read())
        keys = [c.args[0] for c in tree.find_all(nodes.Call) if is_gettext(c)]
        used |= {k.value for k in keys}
        for node in tree.find_all((nodes.TemplateData, nodes.Const)):
            text = node.data if isinstance(node, nodes.TemplateData) else node.value
            if isinstance(text, str) and HEBREW.search(text) and not any(node is k for k in keys):
                loose.append(f"{name}: {text.strip()[:50]}")
    return used, loose


def python() -> set[str]:
    used = set()
    for name in ("main.py", "ledger.py", "control.py", "auth.py"):
        with open(os.path.join(APP, name), encoding="utf-8") as f:
            for call in ast.walk(ast.parse(f.read())):
                if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_" \
                        and isinstance(call.args[0], ast.Constant):
                    used.add(call.args[0].value)
    return used


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w*)\}", text))


class TranslationTest(unittest.TestCase):
    def test_pages_show_no_untranslated_hebrew(self):
        self.assertEqual(templates()[1], [])
        with open(os.path.join(APP, "static", "app.js"), encoding="utf-8") as f:
            self.assertIsNone(HEBREW.search(f.read()))

    def test_every_text_is_translated(self):
        used = templates()[0] | python() | LABELS
        for lang, catalog in i18n.CATALOGS.items():
            with self.subTest(lang=lang):
                self.assertEqual(sorted(used - set(catalog)), [], "missing")
                self.assertEqual(sorted(set(catalog) - used), [], "no longer used")
                wrong = [k for k, v in catalog.items() if placeholders(k) != placeholders(v) or not v.strip()]
                self.assertEqual(wrong, [], "placeholders must match")

    def test_catalog_files_are_sorted(self):
        """Sorted keys keep diffs small and duplicates visible."""
        for lang in i18n.CATALOGS:
            with open(os.path.join(APP, "locales", f"{lang}.json"), encoding="utf-8") as f:
                pairs = json.load(f, object_pairs_hook=lambda p: p)
            self.assertEqual([k for k, _ in pairs], sorted({k for k, _ in pairs}), lang)

    def test_lookup(self):
        token = i18n.current.set("en")
        try:
            self.assertEqual(i18n._("אין דירה {apt}", apt=7), i18n.CATALOGS["en"]["אין דירה {apt}"].format(apt=7))
            self.assertEqual(i18n._("not in the catalogue"), "not in the catalogue")
        finally:
            i18n.current.reset(token)
        self.assertEqual(i18n._("אין דירה {apt}", apt=7), "אין דירה 7")
        self.assertEqual(i18n.pick("xx"), "he")


if __name__ == "__main__":
    unittest.main()
