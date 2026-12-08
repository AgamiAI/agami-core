#!/usr/bin/env python3
"""
Model-explorer renderer for the agami-model skill.

Walks every YAML under <artifacts_dir>/<profile>/ exactly once, builds a
compact manifest of schemas → tables → fields (with current excluded /
review_state per entity), and writes a self-contained HTML file that lets
the user search the model and queue exclude / include actions for tables
and columns. Stdlib only (yaml is from PyYAML, the same dep used elsewhere
in the plugin).

This script does the YAML reading so the LLM doesn't have to. Total cost
per render: zero LLM tokens for the file walk, plus the one-shot write
cost of the static HTML template.

Usage:

    python3 render_model_explorer.py \\
        --profile main \\
        --artifacts-dir ~/agami-artifacts \\
        --out <artifacts_dir>/local/model/20260512-101500.html

The HTML's MANIFEST_JSON schema is documented at the top of
shared/model-explorer-template.html.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

import _interp  # noqa: F401 — re-exec under agami's configured interpreter if PyYAML is missing
import _scratch_out
from _page_fill import fill, html_text
from _read_only_view import make_read_only, make_saving, saved_signoff

SHARED_DIR = Path(__file__).resolve().parent.parent / "shared"
TEMPLATE_PATH = SHARED_DIR / "model-explorer-template.html"
LOGO_DARK_PATH = SHARED_DIR / "agami-logo-dark.svg"
LOGO_LIGHT_PATH = SHARED_DIR / "agami-logo-light.svg"
# `--section` → the Review tab's kind piles it opens on, first found first (the labels the page's
# REVIEW_GROUPS use): a model whose joins all cross schemas has only the second join pile.
REVIEW_SECTIONS = {
    "metrics": ["Metrics"],
    "entities": ["Entities"],
    "joins": ["Joins", "Cross-schema joins"],
}


def signoff_date(raw: Any) -> str:
    """`signed_off_at` as the page shows it ("12 Nov 2026"), or "" when it is missing or not a date.
    Sign-offs are stamped as ISO text, but a hand-edited YAML can hold anything; an unreadable
    value shows no date rather than a wrong one or an error."""
    if isinstance(raw, (datetime.datetime, datetime.date)):   # YAML can load an unquoted date as one
        d = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return ""
        try:
            d = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return ""
    return f"{d.day} {d:%b %Y}"   # not %-d: glibc-only, Windows raises


def _signoff(obj: Any) -> dict:
    """Who signed an item off, in what role, and when: the Status column's approval tag."""
    at = getattr(obj, "signed_off_at", None)
    return {"signed_off_by": getattr(obj, "signed_off_by", None),
            "signed_off_role": getattr(obj, "signed_off_role", None),
            "signed_off_at": str(at) if at else None, "signed_off_date": signoff_date(at)}


def cross_datasource_links(artifacts_dir: Path, datasource: str) -> list[dict]:
    """The organization's cross-datasource joins that touch `datasource`, from organization.yaml
    (the parent of the profile dir) through its own loader. Rows are never joined across two
    databases: the assistant asks each one its own question and combines the answers. A deployment
    without a record, or with one that does not load, has none to show rather than no page."""
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from semantic_model import org_record as _OR
    try:
        record = _OR.load_org_record(artifacts_dir)
    except Exception as e:   # a broken organization.yaml must not take the explorer down with it
        sys.stderr.write(f"agami: organization.yaml did not load, so no cross-datasource joins are shown ({e})\n")
        return []
    out: list[dict] = []
    for b in (record.cross_datasource_relationships if record else []):
        if datasource not in (b.from_datasource, b.to_datasource):
            continue
        out.append({
            "qname": "org~" + "|".join([b.from_datasource, b.from_dataset, ",".join(b.from_columns),
                                        b.to_datasource, b.to_dataset, ",".join(b.to_columns)]),
            "name": b.name or "",
            "from_datasource": b.from_datasource, "from_dataset": b.from_dataset,
            "from_columns": list(b.from_columns),
            "to_datasource": b.to_datasource, "to_dataset": b.to_dataset, "to_columns": list(b.to_columns),
            "cardinality": b.relationship or "", "description": b.description, "executable": b.executable,
            "review_state": b.review_state, "confidence": b.confidence,
            "excluded": b.review_state == "rejected", **_signoff(b),
        })
    return out


def approval_summary(manifest: dict) -> dict:
    """The strip under the header: how many metrics, joins and cross-datasource joins are approved,
    of those still in the model (a rejected one is out of it), and the last approval a person made."""
    def tally(items: list[dict]) -> dict:
        live = [x for x in items if not x.get("excluded")]
        return {"approved": sum(1 for x in live if x.get("review_state") == "approved"), "total": len(live)}

    every = (manifest["metrics"] + manifest["entities"] + manifest["relationships"]
             + manifest["cross_relationships"] + manifest["cross_datasource_relationships"])
    last: dict = {}
    for x in every:
        if x.get("review_state") != "approved" or x.get("signed_off_role") == "system":
            continue
        try:
            at = datetime.datetime.fromisoformat(str(x.get("signed_off_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        at = at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)   # a bare date compares too
        if not last or at > last["_at"]:
            last = {"_at": at, "by": x.get("signed_off_by") or "", "date": x.get("signed_off_date") or ""}
    last.pop("_at", None)
    return {"metrics": tally(manifest["metrics"]),
            "joins": tally(manifest["relationships"] + manifest["cross_relationships"]),
            "cross_datasource": tally(manifest["cross_datasource_relationships"]),
            "last": last}


def has_pending_review(manifest: dict) -> bool:
    """Anything waiting on the Review tab: unreviewed or stale metrics, entities and joins (in an
    area or between two), columns agami couldn't read, and placeholder values nobody has named."""
    for arr in (manifest["metrics"], manifest["entities"], manifest["relationships"],
                manifest["cross_relationships"]):
        if any(x.get("review_state") in ("unreviewed", "stale") and not x.get("excluded") for x in arr):
            return True
    for sc in manifest["schemas"]:
        for t in sc.get("tables", []):
            if t.get("description_source") == "ai_unknown" and not t.get("excluded"):
                return True
            if any(f.get("description_source") == "ai_unknown" and not f.get("excluded")
                   for f in t.get("fields", [])):
                return True
            if not t.get("excluded") and t.get("review_state") != "stale" and any(
                    p.get("review_state") == "unreviewed"
                    for f in t.get("fields", []) if not f.get("excluded") and f.get("review_state") != "stale"
                    for p in f.get("placeholders", [])):
                return True
    return False


def ambiguity_areas(org: Any) -> dict[str, list[str]]:
    """Each ambiguity's name → the subject areas it shows on: the areas whose schema reply, served by
    core, reaches it. Asked of core itself (tools._add_ambiguities, with an area scope and nothing
    opened, so every entry the area reaches comes back as a signpost) rather than restated here,
    because the rule weighs column-group restrictions, schemas and cross-area metrics, and a copy
    drifts on each. One tied to nothing belongs to the whole datasource and shows on no area page."""
    import tools

    all_metrics = tools._all_metrics(org)
    out: dict[str, list[str]] = {}
    for sa in org.subject_areas:
        scope = tools.Scope(level="area", area=sa.name, tables=())
        reply: dict[str, Any] = {}
        tools._add_ambiguities(reply, org, scope, tools._scoped_metrics(org, all_metrics, scope))
        for s in reply.get("ambiguity_signposts", []):
            out.setdefault(s["name"], []).append(sa.name)
    return out


def ambiguities_for_page(org: Any, served: Callable[[], Any]) -> list[dict]:
    """The datasource's declared ambiguities (#473), as the page shows them, read-only: each option's
    `how` (shown on the overview only), what it is tied to, and the areas it shows on. `served` is the
    model as the server loads it, without rejected entries: the page's `org` keeps them so they can be
    toggled, and a rejected metric or table must not make an ambiguity look as if it reaches an area."""
    declared = getattr(org, "ambiguities", None) or []
    areas = ambiguity_areas(served()) if declared else {}
    return [{
        "name": a.name, "when": a.when, "behaviour": a.behaviour,
        "options": [{"label": o.label, "how": o.how, "default": o.default} for o in a.options],
        "metrics": list(a.metrics), "tables": list(a.applies_to), "columns": list(a.columns),
        "column_groups": list(a.column_groups), "areas": areas.get(a.name, []),
    } for a in declared]


def build_manifest(profile_dir: Path, profile: str) -> dict:
    """Build the explorer manifest from the semantic model. Subject areas map to
    the explorer's top-level groups ("schemas"), tables → tables, columns → fields.
    Loads with include_rejected=True so excluded entries show (toggleable in the UI).
    """
    import sys as _sys
    _scripts = str(Path(__file__).resolve().parent)
    if _scripts not in _sys.path:
        _sys.path.insert(0, _scripts)
    from semantic_model import build as _B
    from semantic_model import loader as _L

    org = _L.load_datasource(profile_dir, include_rejected=True)
    storage_type = (org.storage_connections[0].storage_type
                    if getattr(org, "storage_connections", None) else "")
    out_schemas: list[dict] = []
    total_tables = total_fields = total_excluded_tables = total_excluded_fields = 0
    # flat top-level lists (each entry tagged with its `area`) — mirrors the existing
    # flat metrics section, so the template renders them with one proven pattern
    metrics_out: list[dict] = []
    entities_out: list[dict] = []
    rels_out: list[dict] = []
    examples_out: list[dict] = []
    areas_out: list[dict] = []

    datasource_md_path = profile_dir / "datasource.md"
    datasource_md = datasource_md_path.read_text(encoding="utf-8") if datasource_md_path.exists() else ""
    import re as _re

    from semantic_model import org_draft as _OD
    # `datasource_md` is the human's narrative ONLY — this is what the edit box writes back,
    # so model facts must never be folded in here (or saving would persist them). If blank,
    # offer the starter prompt. The model-derived summary (subject areas, conventions, decoded
    # glossary) is a SEPARATE read-only field, computed fresh — see `derived_context`.
    if not _re.sub(r"<!--.*?-->", "", datasource_md, flags=_re.DOTALL).strip():
        datasource_md = _OD.starter_datasource_md(org)
    # Read-only derived block WITHOUT the curated glossary — that's rendered as an editable
    # panel (the curated key_terminology is a first-class structured field users add/correct).
    derived_context_md = _OD.derived_context(org, with_curated_glossary=False)
    key_terminology = dict(getattr(org, "key_terminology", {}) or {})

    from semantic_model import curate as _C
    log: list = []
    log_read = False

    def since_approval(kind: str, area: Any, obj: Any) -> dict:
        """What changed on a stale item since its approval, for the Review tab (#537)."""
        nonlocal log, log_read
        if obj.review_state != "stale":
            return {}
        if not log_read:
            log, log_read = _C.read_log(profile_dir), True
        return {"changes_since_approval": _C.since_approval(profile_dir, kind, area, obj, log=log)}

    for sa in org.subject_areas:
        out_tables: list[dict] = []
        for t in sa.tables_defined:
            total_tables += 1
            t_excluded = t.review_state == "rejected"
            if t_excluded:
                total_excluded_tables += 1
            qname = f"{sa.name}.{t.name}"
            # column → its semantic group (for the wide-table grouped view); a column may
            # appear in at most one group, so invert the table's column_groups once.
            col_group = {cn: gname for gname, members in (t.column_groups or {}).items()
                         for cn in members}
            fields_out: list[dict] = []
            for c in t.columns:
                total_fields += 1
                f_excluded = c.review_state == "rejected"
                if f_excluded:
                    total_excluded_fields += 1
                fields_out.append({
                    "name": c.name, "qname": f"{qname}.{c.name}", "type": c.type,
                    "description": c.description, "description_source": c.description_source,
                    "aggregation": c.aggregation,
                    "review_state": c.review_state,
                    "origin": "", "confidence": c.confidence, "excluded": f_excluded,
                    "sensitive": c.sensitive,
                    # broader "might be PII" the strict flag missed — drives the PII tab's
                    # suspected tier (review aid; never auto-marks).
                    "suspected_pii": (not c.sensitive) and _B.suspected_reason(c.name, c.caveats, t.name) is not None,
                    "unit": c.unit, "caveats": c.caveats,
                    "placeholders": [p.model_dump(exclude_none=True) for p in c.placeholders],
                    "date_format": c.date_format, "timezone": c.timezone,
                    "group": col_group.get(c.name, ""),
                })
            out_tables.append({
                "name": t.name, "qname": qname, "description": t.description,
                "description_source": t.description_source,
                "row_count": (t.performance_hints.estimated_row_count
                              if t.performance_hints else None),
                "review_state": t.review_state, "origin": "", "excluded": t_excluded,
                "yaml_path": f"subject_areas/{sa.name}/tables/{t.name}.yaml",
                # the SELECT a table defined by SQL rather than stored stands for ("Defining SQL")
                "defining_sql": (t.sql or "") if t.source_type == "sql" else "",
                "grain": t.grain, "unique_keys": t.unique_keys, "caveats": t.caveats, "default_filters": t.default_filters,
                "synonyms": [], "area": sa.name, "db_schema": t.schema_name or "",
                # ordered group names for the wide-table grouped field view (empty on
                # narrow tables — the UI then just lists fields flat)
                "column_groups": list((t.column_groups or {}).keys()),
                "column_group_descriptions": t.column_group_descriptions or {},
                "fields": fields_out,
            })

        for e in sa.entities:
            entities_out.append({
                "name": e.name, "qname": f"{sa.name}.{e.name}", "plural": e.plural,
                "other_names": e.other_names, "value_pattern": e.value_pattern,
                "maps_to": [f"{m.table}.{m.column}" for m in e.maps_to],
                "primary_table": e.resolved_primary_table,
                "description": e.description, "review_state": e.review_state,
                "confidence": e.confidence, "excluded": e.review_state == "rejected",
                **_signoff(e),
                "rule": 2, "area": sa.name, **since_approval("entity", sa.name, e),
            })

        for mm in sa.metrics:
            metrics_out.append({
                "name": mm.name, "qname": f"{sa.name}.{mm.name}", "calculation": mm.calculation,
                "bindings": mm.bindings, "unit": mm.unit, "other_names": mm.other_names,
                "non_additive_dimensions": mm.non_additive_dimensions,
                "semi_additive_agg": mm.semi_additive_agg,
                "source_tables": mm.source_tables, "primary_table": mm.primary_table,
                "description": mm.description, "caveats": mm.caveats,
                "review_state": mm.review_state, "confidence": mm.confidence,
                "excluded": mm.review_state == "rejected",
                **_signoff(mm),
                "rule": 1, "area": sa.name, **since_approval("metric", sa.name, mm),
            })

        for r in sa.relationships:
            rels_out.append({
                "qname": f"{sa.name}.{_join_key(r)}",
                "from_table": r.from_table, "from_column": r.from_column,
                "to_table": r.to_table, "to_column": r.to_column, "on": r.on,
                "from_schema": r.from_schema, "to_schema": r.to_schema,
                "cross_schema": r.cross_schema,
                "cardinality": r.relationship, "description": r.description,
                "review_state": r.review_state, "confidence": r.confidence,
                "excluded": r.review_state == "rejected",
                **_signoff(r),
                "rule": 2, "area": sa.name, **since_approval("relationship", sa.name, r),
            })

        for i, ex in enumerate(_L.list_prompt_examples(profile_dir, sa.name)):
            examples_out.append({
                "n": i, "qname": f"{sa.name}#{i}", "question": ex.get("question", ""),
                "sql": ex.get("sql", ""), "tables": ex.get("tables", []),
                "source": ex.get("source", ""), "status": ex.get("status", ""), "area": sa.name,
            })

        out_schemas.append({"name": sa.name, "description": sa.description, "tables": out_tables})

        # subject-area metadata for the Subject Areas tab (a subject area is the
        # model's primary unit — the engine proposes one for small DBs, several for large)
        db_schemas = sorted({t.schema_name for t in sa.tables_defined if t.schema_name})
        areas_out.append({
            "name": sa.name,
            "description": sa.description,
            "default_time_window": sa.default_time_window,
            "db_schemas": db_schemas,
            "tables": [t.name for t in sa.tables_defined],
            "table_count": len(sa.tables_defined),
            "entity_count": len(sa.entities),
            "metric_count": len(sa.metrics),
            "relationship_count": len(sa.relationships),
        })

    # org-level cross-area joins (edges between two subject areas)
    cross_out: list[dict] = []
    for r in getattr(org, "cross_subject_area_relationships", []) or []:
        fa = getattr(r, "from_subject_area", "")
        ta = getattr(r, "to_subject_area", "")
        cross_out.append({
            "qname": f"{fa}~{ta}.{_join_key(r)}",
            "from_subject_area": fa, "to_subject_area": ta,
            "from_table": r.from_table, "from_column": r.from_column,
            "to_table": r.to_table, "to_column": r.to_column, "on": r.on,
            "from_schema": r.from_schema, "to_schema": r.to_schema,
            "cross_schema": r.cross_schema,
            "cardinality": r.relationship, "description": r.description,
            "review_state": r.review_state, "confidence": r.confidence,
            "excluded": r.review_state == "rejected",
            **_signoff(r),
            # rendered as a reviewable join (Joins tab + Review queue), like intra-area joins;
            # `area` (the from-side) is what a curate op targets — the org-level fallback in
            # curate resolves it to cross_subject_area_relationships.
            "rule": 2, "cross_area": True, "area": fa, **since_approval("relationship", fa, r),
        })

    # organization-level joins between this datasource and another (organization.yaml, one level up)
    xds_out = cross_datasource_links(profile_dir.parent, profile_dir.name)

    manifest = {
        "profile": profile,
        "datasource_name": org.datasource,
        "description": org.description or "",
        # name and type only, as the admin explorer shows them: a connection's config holds hosts
        # and credential references, which have no place on a page.
        "storage_connections": [{"name": c.name, "storage_type": c.storage_type}
                                for c in (org.storage_connections or [])],
        "ambiguities": ambiguities_for_page(org, lambda: _L.load_datasource(profile_dir)),
        # the overview's Fiscal year figure, drawn only once a person has stated it: core's own rule,
        # under which a month other than January on file counts as stated even without the flag
        "fiscal_year_start_month": None if org.fiscal_year_start_unasked() else org.fiscal_year_start_month,
        "datasource_md": datasource_md,
        # model-derived domain summary (read-only in the UI; not part of the editable file)
        "derived_context_md": derived_context_md,
        # the curated glossary (term → definition) — EDITABLE in the explorer, written back
        # via `cli set-terminology`. Separate from the read-only derived block above.
        "key_terminology": key_terminology,
        "storage_type": storage_type,
        "totals": {
            "schemas": len(out_schemas), "subject_areas": len(areas_out),
            "tables": total_tables, "fields": total_fields,
            "excluded_tables": total_excluded_tables, "excluded_fields": total_excluded_fields,
            "metrics": len(metrics_out), "entities": len(entities_out),
            "relationships": len(rels_out), "examples": len(examples_out), "named_filters": 0,
            "cross_relationships": len(cross_out),
            "cross_datasource_relationships": len(xds_out),
            "ambiguities": len(getattr(org, "ambiguities", None) or []),
            # the model was validated on write (the loader only succeeds on a valid tree),
            # so a successful render implies a structurally-valid model.
            "validated": True,
        },
        "schemas": out_schemas, "subject_areas": areas_out, "cross_relationships": cross_out,
        "cross_datasource_relationships": xds_out,
        "metrics": metrics_out, "entities": entities_out,
        "relationships": rels_out, "examples": examples_out, "named_filters": [],
    }
    manifest["approvals"] = approval_summary(manifest)
    return manifest


def render(*, title: str, profile: str, manifest: dict) -> str:
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    logo_dark = LOGO_DARK_PATH.read_text(encoding="utf-8") if LOGO_DARK_PATH.exists() else ""
    logo_light = LOGO_LIGHT_PATH.read_text(encoding="utf-8") if LOGO_LIGHT_PATH.exists() else ""
    theme_css = (SHARED_DIR / "theme.css").read_text(encoding="utf-8")

    # The manifest embeds arbitrary model text (descriptions, datasource.md, SQL).
    # Escape `</` so a `</script>` in that text can't terminate the <script> block that
    # holds `const manifest = …` (JS unescapes `<\/` back to `</`). The template's doc
    # comment carries no real `{{…}}` tokens, so a `-->` in the text can't close it.
    manifest_json = json.dumps(manifest, separators=(",", ":")).replace("</", "<\\/")

    # Human-readable generation timestamp (e.g. "10 Jun 2026, 13:57 UTC") — the
    # explorer shows this verbatim, so format it here rather than re-parsing ISO in JS.
    now = datetime.datetime.now(datetime.timezone.utc)
    generated_at = f"{now.day} {now:%b %Y, %H:%M} UTC"  # not %-d: glibc-only, Windows raises

    # One pass: model text that names a placeholder stays text instead of being filled in by a
    # later replace, which would splice a stylesheet into the manifest and stop the page loading.
    return fill(template, {
        "REPORT_TITLE": html_text(title),
        "PROFILE": html_text(profile),
        "GENERATED_AT": generated_at,
        "MANIFEST_JSON": manifest_json,
        "AGAMI_LOGO_DARK_TEXT": logo_dark,
        "AGAMI_LOGO_LIGHT_TEXT": logo_light,
        "THEME_CSS": theme_css,
    })


def _join_key(r: Any) -> str:
    """A key that tells joins between the SAME two tables apart — one per date or person role. The
    table pair alone gave every date role's join the same key, so approving one approved (and overwrote) all.
    Each table carries its schema when it has one, so sales.orders and archive.orders stay apart."""
    ft = f"{r.from_schema}:{r.from_table}" if r.from_schema else r.from_table
    tt = f"{r.to_schema}:{r.to_table}" if r.to_schema else r.to_table
    if r.from_column and r.to_column:
        return f"{ft}.{r.from_column}->{tt}.{r.to_column}"
    digest = hashlib.sha1(" ".join((r.on or "").split()).encode("utf-8")).hexdigest()[:8]
    return f"{ft}->{tt}#{digest}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--profile", required=True,
                   help="Profile name (e.g., 'main', 'staging', 'analytics')")
    p.add_argument("--artifacts-dir", required=True,
                   help="Root artifacts directory (typically ~/agami-artifacts)")
    p.add_argument("--title",
                   help="Dashboard title (default: 'Model explorer · <profile>')")
    p.add_argument("--out", required=True,
                   help="Output HTML path")
    p.add_argument("--manifest-out",
                   help="Optional: also dump the raw manifest JSON to this path")
    p.add_argument("--initial-tab", default="auto",
                   choices=["auto", "datasource", "tables", "pii", "metrics", "entities",
                            "joins", "cross_datasource", "examples", "review", "queued"],
                   help="Tab the dashboard opens on. 'auto' (default) opens on Review when "
                        "anything needs sign-off, else the Overview ('datasource'); 'review' forces the sign-off queue; "
                        "'pii' the personal-data columns.")
    p.add_argument("--section", choices=sorted(REVIEW_SECTIONS),
                   help="With --initial-tab review: open on this kind of item, so a review card "
                        "lands on the list it was asking about.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true",
                      help="hide the change controls and paste-back dialog (the view shown from a question card)")
    mode.add_argument("--save-to-helper", action="store_true",
                      help="a page whose Save button posts its decisions to the helper serving it "
                           "(serve_page.py --decisions); approvals are signed as the saved identity")
    args = p.parse_args()

    # Under the guard the paths are checked before anything resolves them: resolving a UNC path on
    # Windows contacts the share (and sends the person's credentials) even if it is then refused.
    mpath = None
    if _scratch_out.guarded():
        try:
            out_path = _scratch_out.scratch_file(args.out, _scratch_out.PAGE)
            if args.manifest_out:
                mpath = _scratch_out.scratch_file(args.manifest_out, ("json",))
        except _scratch_out.Refused as e:
            return _scratch_out.refuse("render_model_explorer.py", e)
    else:
        out_path = Path(os.path.expanduser(args.out)).resolve()
        if args.manifest_out:
            mpath = Path(os.path.expanduser(args.manifest_out)).resolve()
    artifacts_dir = Path(os.path.expanduser(args.artifacts_dir)).resolve()
    profile_dir = artifacts_dir / args.profile
    if not profile_dir.is_dir():
        sys.stderr.write(f"agami: profile dir not found at {profile_dir}\n")
        return 1

    manifest = build_manifest(profile_dir, args.profile)
    # 'auto' default: lead with the sign-off queue when anything waits on it, else the Overview (the 'datasource' tab),
    # which says what the model is about before its parts.
    initial = args.initial_tab
    if initial == "auto":
        initial = "review" if has_pending_review(manifest) else "datasource"
    manifest["initial_tab"] = initial
    if args.section:
        if initial != "review":
            sys.stderr.write("agami: --section needs --initial-tab review\n")
            return 2
        manifest["initial_section"] = REVIEW_SECTIONS[args.section]
    signoff = saved_signoff(artifacts_dir)
    manifest["signoff"] = signoff
    if not manifest["schemas"]:
        sys.stderr.write(
            f"agami: no subject areas found in {profile_dir}. Run /agami-connect first.\n"
        )
        return 1

    title = args.title or f"Model explorer · {args.profile}"
    html = render(title=title, profile=args.profile, manifest=manifest)
    if args.read_only:
        html = make_read_only(html)
    elif args.save_to_helper:
        html = make_saving(html, signoff)
    _scratch_out.save(out_path, html)

    if mpath is not None:
        _scratch_out.save(mpath, json.dumps(manifest, indent=2))

    t = manifest["totals"]

    def _plural(n: int, word: str) -> str:
        return f"{n} {word}{'' if n == 1 else 's'}"

    print(
        f"Wrote {out_path} "
        f"({_plural(t['schemas'], 'subject area')} · {_plural(t['tables'], 'table')} · "
        f"{_plural(t['fields'], 'field')}; "
        f"{t['excluded_tables']} tables + {t['excluded_fields']} columns currently excluded)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
