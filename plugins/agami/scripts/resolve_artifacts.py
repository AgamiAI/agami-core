#!/usr/bin/env python3
"""Where this run's model lives: the artifacts folder, the profile and its credentials path, in one call.

Every skill runs this first, before it checks credentials or reads a model, and uses only its answer
afterwards. A skill that worked the folder out in prose read `<artifacts_dir>/local/credentials`
before it had applied `AGAMI_ARTIFACTS_DIR`, so it looked in `~/agami-artifacts`, found nothing, and
either sent the person to connect again or went looking through the home folder and picked up another
model's folder, which it then wrote into. Resolving here, with the same `agami_paths` every script
uses, leaves one answer and nowhere else to look.

Unlike `connect_resolve.py` it scores no interpreter and runs no subprocess, so it is cheap enough to be
every skill's first call.

Output (the standard refactor contract):
  {
    "ok": true,
    "data": {
      "status": "ready" | "no_model" | "choose_profile",
      "artifacts_dir": "/Users/me/agami-artifacts",
      "artifacts_dir_source": "env" | "pointer" | "default",
      "profile": "main" | null,     # null unless one was named, or exactly one model exists
      "profile_source": "explicit" | "env" | "active_profile" | "only_model" | null,
      "profile_dir": "/Users/me/agami-artifacts/main" | null,
      "credentials_path": "/Users/me/agami-artifacts/local/credentials",
      "credentials_present": bool,  # the profile has a [section] there; no value is read out
      "models": ["main", "staging"],  # every profile in the folder that has a datasource.yaml
      "detail": "..."               # one plain line to say when status is not "ready"
    },
    "anomalies": [],
    "needs_judgment": null
  }

`status`:
  - "ready"          — the profile has a model (`<artifacts_dir>/<profile>/datasource.yaml`).
  - "no_model"       — the resolved profile has none, or the folder has no model at all. `detail` names
                       the folder; the skill says it and stops, and never looks anywhere else.
  - "choose_profile" — several profiles have a model and none is active: ask which (`models`).

Stdlib only. Never raises; always exits 0 with the JSON on stdout.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
from pathlib import Path

from _agami_lib import ensure_importable  # noqa: E402

ensure_importable()
import agami_paths  # noqa: E402


def artifacts_dir_source() -> str:
    """Where `agami_paths.artifacts_dir()` found the folder, in its own order."""
    if os.environ.get("AGAMI_ARTIFACTS_DIR"):
        return "env"
    try:
        if (
            agami_paths.POINTER_PATH.exists()
            and agami_paths.POINTER_PATH.read_text(encoding="utf-8").strip()
        ):
            return "pointer"
    except OSError:
        pass
    return "default"


def models_in(art: Path) -> list[str]:
    """Every profile directly under `art` that has a model. Only the folder itself is read: a model
    anywhere else belongs to another folder, and this run was not pointed at it."""
    try:
        return sorted(d.name for d in art.iterdir() if (d / "datasource.yaml").is_file())
    except OSError:
        return []


def _active_profile(art: Path, anomalies: list) -> str | None:
    cfg = agami_paths.config_path(art)
    if not cfg.is_file():
        return None
    try:
        return json.loads(cfg.read_text(encoding="utf-8")).get("active_profile") or None
    except (OSError, ValueError, AttributeError) as e:
        anomalies.append({"kind": "config_unreadable", "where": str(cfg), "detail": str(e)})
        return None


def _has_section(creds: Path, profile: str | None, anomalies: list) -> bool:
    if not profile or not creds.is_file():
        return False
    cp = configparser.ConfigParser()
    try:
        cp.read(creds, encoding="utf-8-sig")
    except (OSError, configparser.Error) as e:
        anomalies.append({"kind": "credentials_unparseable", "where": str(creds), "detail": str(e)})
        return False
    return cp.has_section(profile)


def _detail(
    status: str, art: Path, profile: str | None, source: str | None, models: list[str]
) -> str:
    if status == "choose_profile":
        return f"{art} holds more than one model ({', '.join(models)}) and none is active."
    if status != "no_model":
        return ""
    if not models:
        return f"There is no model in {art}."
    others = f"Databases with a model there: {', '.join(models)}."
    if source == "env":
        return (
            f"AGAMI_PROFILE is set to '{profile}', and {art} has no model for it. {others} "
            f"Unset AGAMI_PROFILE or set it to one of them."
        )
    return f"{art} has no model for '{profile}'. {others}"


def resolve(profile_arg: str | None = None) -> dict:
    anomalies: list = []
    art = agami_paths.artifacts_dir()
    models = models_in(art)

    # explicit → AGAMI_PROFILE → .config's active_profile → the only model in the folder. No made-up
    # fallback name: with several models and nothing active, the person is asked, never guessed for.
    profile, source = None, None
    if profile_arg:
        profile, source = profile_arg, "explicit"
    elif os.environ.get("AGAMI_PROFILE"):
        profile, source = os.environ["AGAMI_PROFILE"], "env"
    else:
        active = _active_profile(art, anomalies)
        if active:
            profile, source = active, "active_profile"
        elif len(models) == 1:
            profile, source = models[0], "only_model"

    if profile and profile in models:
        status = "ready"
    elif profile is None and len(models) > 1:
        status = "choose_profile"
    else:
        status = "no_model"

    creds = agami_paths.credentials_path(art)
    data = {
        "status": status,
        "artifacts_dir": str(art),
        "artifacts_dir_source": artifacts_dir_source(),
        "profile": profile,
        "profile_source": source,
        "profile_dir": str(agami_paths.profile_dir(profile, art)) if profile else None,
        "credentials_path": str(creds),
        "credentials_present": _has_section(creds, profile, anomalies),
        "models": models,
        "detail": _detail(status, art, profile, source, models),
    }
    return {"ok": True, "data": data, "anomalies": anomalies, "needs_judgment": None}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Resolve the artifacts folder, profile and credentials path."
    )
    ap.add_argument(
        "--profile", default=None, help="use this profile (a page's `profile:` line, a picked card)"
    )
    args = ap.parse_args(argv)
    print(json.dumps(resolve(args.profile), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
