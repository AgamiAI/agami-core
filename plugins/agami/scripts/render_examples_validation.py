#!/usr/bin/env python3
"""
Examples-validation dashboard renderer.

Reads plugins/agami/shared/examples-validation-template.html, substitutes
placeholders, and writes a self-contained HTML file. Stdlib only.

Used by agami-connect Phase 6 to render every seed example as a card so the
user can validate / reject / edit each one before they're trusted as
few-shot anchors. Validated examples are also candidates for tests.yaml.

Usage:

    python3 render_examples_validation.py \\
        --title "Seed examples · default" \\
        --profile default \\
        --items-file /tmp/agami-examples-items.json \\
        --out <artifacts_dir>/local/examples-validation/20260510-141500.html
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

import _scratch_out
from _page_fill import fill, html_text, script_json
from _read_only_view import make_read_only, make_saving, saved_signoff

SHARED_DIR = Path(__file__).resolve().parent.parent / "shared"
TEMPLATE_PATH = SHARED_DIR / "examples-validation-template.html"
LOGO_DARK_PATH = SHARED_DIR / "agami-logo-dark.svg"
LOGO_LIGHT_PATH = SHARED_DIR / "agami-logo-light.svg"


VALID_STATES = {"unreviewed", "validated", "rejected"}
# The option on agami-connect Phase 6's `Page` card that the person presses once the page is saved.
EXAMPLES_BACK_LABEL = "I've marked them on the page"


def _validate_item(item: dict, idx: int) -> None:
    if not isinstance(item, dict):
        raise ValueError(f"item {idx}: must be an object")
    # `n` is assigned by render() (a stable global 1..N), not required from the caller.
    if "question" not in item or not isinstance(item["question"], str):
        raise ValueError(f"item {idx}: 'question' (string) is required")
    state = item.get("state", "unreviewed")
    if state not in VALID_STATES:
        raise ValueError(
            f"item {idx}: state must be one of {sorted(VALID_STATES)}, got {state!r}"
        )
    rp = item.get("row_preview")
    if rp is not None and not isinstance(rp, list):
        raise ValueError(f"item {idx}: row_preview must be a list of lists")
    if isinstance(rp, list):
        for j, row in enumerate(rp):
            if not isinstance(row, list):
                raise ValueError(f"item {idx}.row_preview[{j}]: must be a list")
    rh = item.get("row_headers")
    if rh is not None and not isinstance(rh, list):
        raise ValueError(f"item {idx}: row_headers must be a list")


def render(
    *,
    title: str,
    profile: str,
    items: list,
) -> str:
    """Render the examples-validation dashboard HTML.

    NOTE: mutates each item's ``n`` in place — assigning a stable global 1..N in render order
    (see the comment below). A caller that still needs the original per-area numbers should copy
    the items first.
    """
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    # `n` is the example's identity end-to-end: the interaction/DOM key, the `#N` label, the
    # reference emitted in the "Generate feedback" block (`edit N` / `note N`), AND the apply
    # lookup (the skill maps `N` -> that example's question). So it MUST be unique + stable per
    # dashboard. `sm seed-validate` numbers seeds 1..k PER AREA, so a dashboard assembled from
    # several areas collides (two `#1`s) — clicking Edit on one card then opened EVERY card that
    # shared that `n`, and the feedback block was ambiguous. The renderer is the assembly
    # chokepoint: renumber to a single global 1..N in render order so every consumer agrees.
    for i, it in enumerate(items, 1):
        if isinstance(it, dict):
            it["n"] = i
    for i, it in enumerate(items):
        _validate_item(it, i)

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    logo_dark_svg = LOGO_DARK_PATH.read_text(encoding="utf-8")
    logo_light_svg = LOGO_LIGHT_PATH.read_text(encoding="utf-8")
    theme_css = (SHARED_DIR / "theme.css").read_text(encoding="utf-8")

    total_rows = sum(int(it.get("row_count") or 0) for it in items)

    # Escape `</` so a `</script>` in an example's question/SQL can't terminate the
    # <script> block holding the items JSON (JS unescapes `<\/` → `</`).
    items_json = json.dumps(items).replace("</", "<\\/")

    # One pass: an example's text is somebody's question and SQL, and a placeholder name in it must
    # stay text rather than be filled in by a later replace.
    return fill(template, {
        "REPORT_TITLE": html_text(title),
        "GENERATED_AT": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "ITEMS_JSON": items_json,
        "PROFILE_JSON": script_json(profile or ""),
        "TOTAL_ROW_COUNT": str(total_rows),
        "AGAMI_LOGO_DARK_TEXT": logo_dark_svg,
        "AGAMI_LOGO_LIGHT_TEXT": logo_light_svg,
        "THEME_CSS": theme_css,
    })


def _read_items(path: str, read=None) -> tuple[object, list]:
    """A file's parsed JSON and its items: a bare array (one area's `sm seed-validate`) or the
    combined `{areas, items, totals}` object it prints for several areas."""
    if read is not None:  # the scratch-only guard's link-safe reader
        doc = json.loads(read(path))
    else:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            doc = json.load(f)
    items = doc.get("items") if isinstance(doc, dict) else doc
    if not isinstance(items, list):
        raise ValueError(f"{path}: must hold a JSON array of items or an object with an "
                         f"'items' array, got {type(doc).__name__}")
    return doc, items


def _split_label(arg: str) -> tuple[str | None, str]:
    """`AREA=PATH` labels a single-area file with its area; a plain path (or one that exists with
    an `=` in its name) has no label."""
    head, sep, rest = arg.partition("=")
    if sep and rest and re.fullmatch(r"[\w.-]+", head) and not os.path.exists(os.path.expanduser(arg)):
        return head, rest
    return None, arg


def _read_files(args: list[str], read=None) -> list[tuple[str, object, list]]:
    """Each `--items-file` as (path, parsed JSON, items), with a file's label copied into its
    items. Refuses a file given twice, and, with several files, an item no area is known for."""
    files, seen = [], {}
    for arg in args:
        area, path = _split_label(arg)
        # Under the guard (`read` given) the key is lexical: resolving links here would follow a
        # file swapped for a network-share link before the no-follow reader could refuse it. Case
        # is folded where the filesystem folds it, so `a.json` and `A.json` stay one file.
        expanded = os.path.expanduser(path)
        real = (os.path.normcase(os.path.normpath(os.path.abspath(expanded))) if read is not None
                else os.path.realpath(expanded))
        if real in seen:
            # Its examples would get two numbers, and write-back keeps only the last.
            raise ValueError(f"{path}: given twice (also as {seen[real]})")
        seen[real] = path
        doc, items = _read_items(path, read)
        if area:
            for it in items:
                if isinstance(it, dict):
                    it.setdefault("area", area)
        files.append((path, doc, items))
    if len(files) > 1:
        unlabelled = [p for p, _, items in files
                      if any(isinstance(it, dict) and not it.get("area") for it in items)]
        if unlabelled:
            # Two areas can share a question; without the area `reject N` can't say which.
            raise ValueError(f"{', '.join(unlabelled)}: items carry no area; label a single area's "
                             "file as AREA=PATH, or run `sm seed-validate` once for all the areas")
    return files


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--title", required=True,
                   help="Dashboard title (e.g., 'Seed examples · default')")
    p.add_argument("--profile", required=True, help="Active profile name")
    p.add_argument("--items-file", required=True, action="append",
                   help="JSON items from `sm seed-validate`: one area's array or the combined "
                        "object for several areas (repeatable; files render in the order given). "
                        "With several files, label a single area's array as AREA=PATH")
    p.add_argument("--out", required=True)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true",
                      help="hide the change controls and paste-back dialog (the view shown from a question card)")
    mode.add_argument("--save-to-helper", action="store_true",
                      help="a page whose Save button posts its decisions to the helper serving it "
                           "(serve_page.py --decisions); needs --artifacts-dir for who signs")
    p.add_argument("--artifacts-dir",
                   help="with --save-to-helper: where local/.config holds the saved sign-off identity")
    args = p.parse_args()
    if args.save_to_helper and not args.artifacts_dir:
        p.error("--save-to-helper needs --artifacts-dir")
    out_path = Path(os.path.expanduser(args.out))
    if _scratch_out.guarded():
        # The page, and each items file (rewritten below with its normalized numbering).
        try:
            out_path = _scratch_out.scratch_file(args.out, _scratch_out.PAGE)
            for spec in args.items_file:
                _scratch_out.scratch_file(_split_label(spec)[1], ("json",))
        except _scratch_out.Refused as e:
            return _scratch_out.refuse("render_examples_validation.py", e)

    try:
        # Under the guard each file is read link-safe (a link swapped in since its check is refused),
        # as the decisions parser reads it.
        files = _read_files(args.items_file,
                            _scratch_out.read_scratch_text if _scratch_out.guarded() else None)
    except ValueError as e:
        sys.stderr.write(f"--items-file {e}\n")
        return 1
    items = [it for _, _, file_items in files for it in file_items]

    html = render(
        title=args.title,
        profile=args.profile,
        items=items,
    )
    if args.read_only:
        html = make_read_only(html)
    elif args.save_to_helper:
        signoff = saved_signoff(Path(os.path.expanduser(args.artifacts_dir)))
        html = make_saving(html, signoff, back_label=EXAMPLES_BACK_LABEL)
    _scratch_out.save(out_path, html)
    # render() normalized `n` to a stable global 1..N (in place). Persist it back so a later
    # apply pass ("edit N" -> the N-th example) resolves against the SAME numbering the dashboard
    # showed — regardless of the per-area numbers the caller wrote. Atomic (temp + os.replace) so a
    # failed write never leaves the items file truncated; non-fatal (the HTML already embeds the
    # normalized numbering), so a write failure warns rather than aborting the render. Each file
    # keeps its own shape; several files share the one numbering.
    for path, doc, _ in files:
        items_path = os.path.expanduser(path)
        try:
            # A fresh temp name, never a fixed `<file>.tmp` a planted link could redirect.
            _scratch_out.save(Path(items_path), json.dumps(doc))
        except OSError as e:
            sys.stderr.write(f"warning: could not normalize {items_path}: {e}\n")
    print(f"Wrote {out_path} ({len(items)} example{'s' if len(items) != 1 else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
