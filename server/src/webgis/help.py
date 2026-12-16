"""The /help page: server/README.md as HTML."""

import re

from markdown_it import MarkdownIt

from webgis.config import SERVER_DIR

README = SERVER_DIR / "README.md"
# Links to other repo files do not resolve on the server; keep only their text.
_REPO_LINK = re.compile(r"\[([^\]]+)\]\((?!https?://)[^)]*\)")

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>web-gis help</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 60rem; padding: 0 1rem; line-height: 1.5; }}
  table {{ border-collapse: collapse; }}
  th, td {{ border: 1px solid #ccc; padding: .3rem .7rem; text-align: left; }}
  th, pre, code {{ background: #f3f3f3; }}
  pre {{ padding: .7rem; overflow-x: auto; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def render_help() -> str:
    text = _REPO_LINK.sub(r"\1", README.read_text(encoding="utf-8"))
    return _PAGE.format(body=MarkdownIt().enable("table").render(text))
