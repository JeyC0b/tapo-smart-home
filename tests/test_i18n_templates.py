"""Both languages, and mistakes in the templates that only show in a browser."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "tapo"
TEMPLATES = sorted((ROOT / "templates").rglob("*.html"))
SCRIPTS = sorted(p for p in (ROOT / "static" / "js").rglob("*.js"))


def flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        out |= flat(v, f"{prefix}{k}.") if isinstance(v, dict) else {prefix + k: v}
    return out


EN, CS = (flat(json.loads((ROOT / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))) for lang in ("en", "cs"))


def test_both_languages_have_the_same_texts_and_variables():
    assert EN.keys() == CS.keys()
    for k in EN:
        assert set(re.findall(r"\{(\w+)\}", EN[k])) == set(re.findall(r"\{(\w+)\}", CS[k])), k


def test_used_texts_exist():
    for p in TEMPLATES + SCRIPTS:
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith(("*", "/*", "//")):
                continue
            for key in re.findall(r"""\bt\(\s*['"]([\w.]+)['"]\s*[,)]""", line):
                assert key in EN, f"{p.name}: {key}"


def test_boolean_attributes_never_get_undefined():
    """Alpine turns `undefined` of an expression with a dot into '', which switches disabled/inert/… ON."""
    for p in TEMPLATES:
        for attr, expr in re.findall(r':(disabled|inert|readonly|required|hidden|open)="([^"]*)"', p.read_text(encoding="utf-8")):
            coerced = re.sub(r"!![\w.\[\]]+(?:\?\.[\w.\[\]]+)+", "", expr)
            assert "?." not in coerced, f'{p.name}: :{attr}="{expr}"'
