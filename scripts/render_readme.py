"""Rebuild README.html from README.md.

    .venv/bin/python scripts/render_readme.py

The result is one self-contained file: the styles are inline and it loads
nothing from anywhere. Needs the ``markdown`` package (in the ``dev`` extra).
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CSS = """
:root { color-scheme: light dark; --text: #1c2128; --muted: #59636e; --line: #d1d9e0; --soft: #f6f8fa;
        --accent: #0969da; --page: #ffffff; }
@media (prefers-color-scheme: dark) {
  :root { --text: #e6edf3; --muted: #9198a1; --line: #3d444d; --soft: #151b23; --accent: #4493f8; --page: #0d1117; }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--text);
       font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
main { max-width: 920px; margin: 0 auto; padding: 40px 24px 80px; }
h1 { font-size: 2em; margin: 0 0 16px; padding-bottom: 10px; border-bottom: 1px solid var(--line); }
h2 { font-size: 1.4em; margin: 44px 0 14px; padding-bottom: 8px; border-bottom: 1px solid var(--line); }
p, ul, table, pre { margin: 0 0 16px; }
ul { padding-left: 26px; }
li { margin: 6px 0; }
a { color: var(--accent); }
code { font: 0.875em/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
       background: var(--soft); border-radius: 5px; padding: 0.15em 0.4em; }
pre { background: var(--soft); border: 1px solid var(--line); border-radius: 8px; padding: 14px 16px; overflow-x: auto; }
pre code { background: none; padding: 0; font-size: 0.85em; }
table { border-collapse: collapse; width: 100%; display: block; overflow-x: auto; }
th, td { border: 1px solid var(--line); padding: 7px 12px; text-align: left; vertical-align: top; }
th { background: var(--soft); font-weight: 600; }
td code { white-space: nowrap; }
nav { background: var(--soft); border: 1px solid var(--line); border-radius: 8px; padding: 14px 18px; margin: 0 0 28px; }
nav strong { display: block; margin-bottom: 6px; }
nav ul { margin: 0; padding-left: 20px; columns: 2; column-gap: 32px; }
nav li { margin: 2px 0; }
@media (max-width: 640px) { nav ul { columns: 1; } }
"""


def render(source: str) -> str:
    try:
        import markdown
    except ImportError:
        raise SystemExit('render_readme: the "markdown" package is missing; install the dev extra: '
                         'uv pip install --python .venv/bin/python -e ".[dev]"')
    converter = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists", "toc"],
                                  extension_configs={"toc": {"toc_depth": "2-2"}})
    body = converter.convert(source)
    title_match = re.search(r"^#\s+(.+)$", source, flags=re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "README"
    contents = "".join(f'<li><a href="#{html.escape(item["id"])}">{html.escape(item["name"])}</a></li>'
                       for item in converter.toc_tokens)          # the sections: toc_depth keeps only level 2
    nav = f"<nav><strong>Contents</strong><ul>{contents}</ul></nav>" if contents else ""
    # The contents list goes right after the opening paragraphs, before the first section.
    head, sep, rest = body.partition("<h2 ")
    body = f"{head}{nav}{sep}{rest}" if sep else body + nav
    return (f'<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{html.escape(title)}</title>\n<style>{CSS}</style>\n</head>\n"
            f"<body>\n<main>\n{body}\n</main>\n</body>\n</html>\n")


def main() -> int:
    source = (ROOT / "README.md").read_text(encoding="utf-8")
    page = render(source)
    target = ROOT / "README.html"
    target.write_text(page, encoding="utf-8")
    print(f"wrote {target} ({len(page):,} characters)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
