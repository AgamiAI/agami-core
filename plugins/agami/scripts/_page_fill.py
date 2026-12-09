"""Fill a page template's `{{NAME}}` placeholders, and write the values for where they land.

Every rendered page carries text nobody vetted: model descriptions, questions, SQL, a title or a
profile name typed into a command. Two rules keep that text from changing the page's code:

  * `fill` substitutes every placeholder in one pass over the template, so a value is never scanned
    again. Chained `str.replace` calls rescan what the earlier ones inserted: a description that
    happens to contain `{{THEME_CSS}}` got the stylesheet spliced into the page's JSON, and the page
    died on load.
  * a value is escaped for its context: `html_text` for text in the HTML, `script_json` for a value
    inside a `<script>` block (a JSON literal, never a raw string between quotes).

Stdlib only.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping

_PLACEHOLDER = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")


def fill(template: str, values: Mapping[str, str]) -> str:
    """`template` with each `{{NAME}}` in `values` replaced, in a single pass. A name not in
    `values` is left as written, so a template's doc comment can mention a placeholder."""
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def html_text(value: object) -> str:
    """`value` as HTML text, safe in an element and in a quoted attribute."""
    return html.escape(str(value), quote=True)


def script_json(value: object, *, compact: bool = False) -> str:
    """`value` as a JSON literal safe inside a `<script>` block; `compact` drops the spaces after
    `,` and `:` for a large payload.

    Every `<` is written `\\u003c`, not only the `<` of `</`: an unbalanced `<!--` followed later by
    `<script` puts the HTML tokenizer in a state where the block's own closing tag no longer closes
    it, so escaping `</` alone is not enough. JSON reads the escape back as `<`."""
    separators = (",", ":") if compact else None
    return json.dumps(value, separators=separators).replace("<", "\\u003c")
