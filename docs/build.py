"""Render the Markdown guide to a buildless GitHub Pages site."""

import argparse
from pathlib import Path
import re

from markdown_it import MarkdownIt


DOCS = Path(__file__).resolve().parent


def render() -> str:
    parser = MarkdownIt().enable("table").disable("html_block").disable("html_inline")
    state = {}
    tokens = parser.parse((DOCS / "guide.md").read_text(encoding="utf-8"), state)
    first_section = next(index for index, token in enumerate(tokens) if token.tag == "h2")
    sections = tokens[first_section:]
    for index, token in enumerate(sections):
        if token.type == "heading_open":
            heading = sections[index + 1].content.lower()
            token.attrSet("id", re.sub(r"[^a-z0-9]+", "-", heading).strip("-"))
    content = parser.renderer.render(sections, parser.options, state)
    template = (DOCS / "site.html").read_text(encoding="utf-8")
    return template.replace("{{CONTENT}}", content)


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--check", action="store_true", help="Check whether index.html matches the guide.")
    args = cli.parse_args()
    destination = DOCS / "index.html"
    page = render()
    if args.check:
        if destination.read_text(encoding="utf-8") != page:
            raise SystemExit("docs/index.html is out of date. Run python3 docs/build.py.")
    else:
        destination.write_text(page, encoding="utf-8")


if __name__ == "__main__":
    main()
