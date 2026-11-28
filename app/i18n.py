"""The interface's languages. The Hebrew text is the key: locales/<lang>.json maps it
to the translation, and a missing one shows the Hebrew. Receipts, PDFs and the texts
sent to residents stay Hebrew whatever language the reader picked."""
import json
import os
from contextvars import ContextVar

LANGUAGES = {"he": "עברית", "en": "English", "ru": "Русский"}
COOKIE = "vaad_lang"
_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locales")
CATALOGS: dict[str, dict[str, str]] = {}
for _lang in ("en", "ru"):
    with open(os.path.join(_dir, f"{_lang}.json"), encoding="utf-8") as f:
        CATALOGS[_lang] = json.load(f)

current: ContextVar[str] = ContextVar("lang", default="he")


def pick(value: str | None) -> str:
    return value if value in LANGUAGES else "he"


def _(hebrew: str, /, **params) -> str:
    """The text in the reader's language, its {placeholders} filled."""
    lang = current.get()
    out = hebrew if lang == "he" else CATALOGS[lang].get(hebrew, hebrew)
    return out.format(**params) if params else out
