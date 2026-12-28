"""Questions that more than one of an organization's datasources have a say in (#475).

Each datasource declares its own ambiguities, so two can disagree about the same question: one says
ask, the other says answer with invoices. Whichever schema the agent happened to open then decided,
and the user was never told there was another reading. Here the declarations are read together and the
most careful one wins: asking costs a message, a wrong reading costs a wrong number.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .models import Ambiguity

_LOG = logging.getLogger(__name__)


def parse_declared(doc: Any, datasource: str) -> list[Ambiguity]:
    """The ambiguities a raw datasource document declares. One that does not validate is skipped and
    logged: another datasource's bad entry must not break this one's reply."""
    entries = doc.get("ambiguities") if isinstance(doc, dict) else None
    out = []
    for e in entries if isinstance(entries, list) else []:
        try:
            out.append(Ambiguity.model_validate(e))
        except ValueError:
            _LOG.warning("skipped an invalid ambiguity in datasource %s", datasource)
    return out


def fold(text: str) -> str:
    """One spelling per name or label: `Net Revenue`, `net_revenue` and `net-revenue` are the same."""
    return " ".join(w for w in re.split(r"[\s_-]+", text.casefold()) if w)


def _default_label(a: Ambiguity) -> str | None:
    return next((fold(o.label) for o in a.options if o.default), None)


def _whens(versions: list[Ambiguity]) -> str:
    """When any of them applies, each distinct condition once."""
    distinct: dict[str, str] = {}
    for v in versions:
        distinct.setdefault(fold(v.when), v.when)
    return " Or: ".join(distinct.values())


def _merged(own: Ambiguity, theirs: list[tuple[str, Ambiguity]]) -> dict[str, Any]:
    """`own` as its datasource serves it, widened by every entry of the same name elsewhere.

    - It asks when any of them asks, or when they would each answer with a different default.
    - It offers every option any of them declares. One only another datasource has names that
      datasource; a label they share keeps this datasource's `how`.
    - It marks a default only when all that declare one agree on it.
    - Its name and anchors stay this datasource's, so a recorded choice still matches its entry."""
    versions = [own, *(a for _, a in theirs)]
    defaults = {d for d in map(_default_label, versions) if d is not None}
    asks = len(defaults) > 1 or any(v.behaviour == "ask" for v in versions)

    options = [o.model_dump(exclude_defaults=True) for o in own.options]
    labels = {fold(o.label) for o in own.options}
    for datasource, a in theirs:
        for o in a.options:
            if fold(o.label) not in labels:
                labels.add(fold(o.label))
                options.append(o.model_dump(exclude_defaults=True) | {"datasource": datasource})
    for o in options:
        o.pop("default", None)
        if len(defaults) == 1 and fold(o["label"]) in defaults:
            o["default"] = True
    return own.model_dump(exclude_defaults=True) | {
        "behaviour": "ask" if asks else own.behaviour,
        "when": _whens(versions),
        "options": options,
        "also_declared_by": list(dict.fromkeys(ds for ds, _ in theirs)),
    }


def across_datasources(
    own: list[Ambiguity], others: dict[str, list[Ambiguity]]
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """`(shared, elsewhere)` for one datasource, given what the organization's others declare.

    `shared`: the served entry, by this datasource's name for it, for each question another also
    declares. `elsewhere`: a signpost for each question only others declare and at least one says to
    ask. Another datasource's `answer_and_offer` says nothing here: it describes how to answer from
    that datasource, and carrying it would put every model's small print in every reply."""
    # Every declaration is kept: one datasource can spell a name two ways, and both have a say.
    by_name: dict[str, list[tuple[str, Ambiguity]]] = {}
    for datasource in sorted(others):
        for a in others[datasource]:
            by_name.setdefault(fold(a.name), []).append((datasource, a))

    shared = {a.name: _merged(a, by_name[fold(a.name)]) for a in own if fold(a.name) in by_name}
    declared_here = {fold(a.name) for a in own}
    elsewhere = []
    for name, theirs in by_name.items():
        asking = next(((ds, a) for ds, a in theirs if a.behaviour == "ask"), None)
        if name in declared_here or asking is None:
            continue
        datasource, a = asking
        elsewhere.append(
            {
                "name": a.name,
                "when": _whens([a, *(v for _, v in theirs)]),
                "open": {"datasource": datasource, "ambiguity_names": [a.name]},
            }
        )
    return shared, elsewhere
