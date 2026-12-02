"""Config loader — reads the judgment layer (config/ or config.example/) into a
typed Config object. The engine has no opinions of its own; everything a person's
search cares about (queries, kill rules, weights, output paths) lives in the five
files this module reads, and nothing here ever writes personal data back out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from engine.radar.rules_engine import (
    DEFAULT_HYBRID_PHRASES,
    DEFAULT_ONSITE_PHRASES,
)

REQUIRED_FILES = ("queries.yaml", "rules.yaml", "weights.yaml", "settings.yaml", "exclusions.txt")


class ConfigError(Exception):
    """Raised for anything wrong with a config directory: missing, malformed, or
    carrying a regex that won't compile. Always names the offending file/key/rule
    so fixing it is a one-line lookup, not an archaeology project."""


@dataclass
class KillRule:
    name: str
    reason: str
    pattern: "re.Pattern[str]"


@dataclass
class Config:
    queries: list
    sites: list
    search_location: str
    hours_old: int
    results_per_query: int
    title_keep: "re.Pattern[str]"
    title_drop: "re.Pattern[str]"
    kill_rules: list
    comp_floor: int
    commute_pattern: "Optional[re.Pattern[str]]"
    onsite_pattern: "Optional[re.Pattern[str]]"
    hybrid_pattern: "Optional[re.Pattern[str]]"
    seniority: "Optional[dict]"
    title_tiers: list
    weights: dict
    output_dir: Path
    state_file: Path
    decisions_path: Path
    tracker_path: "Optional[Path]"
    tracker_active_sections: set
    closed_window_days: int
    followup_after_days: int
    archive_dir: Path
    exclusions: list
    # The warm path's personal data. Inside config/ by convention, like the
    # decision ledger, and for the same reasons: it is judgment and state rather
    # than a path preference, and it inherits config/'s gitignore for free.
    network_dir: "Optional[Path]" = None


def _require(data: dict, key: str, filename: str):
    value = data.get(key)
    if value is None:
        raise ConfigError(f"missing required key {key!r} in {filename}")
    return value


def _require_int(data: dict, key: str, where: str) -> int:
    # PyYAML parses `yes`/`no`/`true`/`false` as bool, and bool is a subclass of
    # int in Python (True == 1), so `isinstance(x, int)` alone lets a typo'd
    # `points: yes` through as a silent 1. A float (`15.0`) passes the "it's a
    # number" instinct too but violates the int contract just as quietly.
    # Both must be rejected explicitly, not just "isn't missing."
    value = _require(data, key, where)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{key!r} in {where} must be an integer, got {value!r}")
    return value


def _optional_path_str(data: dict, key: str, where: str, default: str) -> str:
    # Same optional-key shape as `tracker: null` / followup_after_days — the
    # key may be absent from settings.yaml entirely, in which case `default`
    # applies. A present value must be a string (a path fragment); PyYAML
    # would otherwise parse `archive_dir: yes` as a bool same as the int
    # keys above, which is just as much a typo here as it is for an int.
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"{key!r} in {where} must be a string, got {value!r}")
    # An empty (or whitespace-only) value means "not set", matching how
    # `tracker: ''` already resolves via `or None`. Returning it verbatim
    # instead would resolve the path to the CONFIG'S PARENT directory, which
    # for archive_dir makes the whole repo root the archive and every sibling
    # folder read as an archived application.
    if not value.strip():
        return default
    return value


def _optional_int(data: dict, key: str, where: str, default: int) -> int:
    # Same optional-key shape as `tracker: null` — the key may be absent
    # from settings.yaml entirely, in which case `default` applies. When
    # present it's held to the same int-not-bool guard as comp_floor and
    # weights.yaml `points` (PyYAML parses `yes`/`no` as bool, and bool is
    # an int subclass, so `followup_after_days: yes` would otherwise become
    # a silent 1; a float slips the same "it's a number" instinct).
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{key!r} in {where} must be an integer, got {value!r}")
    return value


def _require_list(data: dict, key: str, where: str, *, allow_empty: bool = False) -> list:
    # A scalar (`searches: Data Engineer` instead of a YAML sequence) loads as
    # a plain str, and str is iterable — code downstream that expects "a list
    # of query strings" would instead silently iterate its characters (one
    # scrape query per letter). Reject anything that isn't a genuine list,
    # every element of which is a string, up front and by name.
    value = _require(data, key, where)
    if not isinstance(value, list):
        raise ConfigError(f"{key!r} in {where} must be a list, got {value!r}")
    if not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{key!r} in {where} must be a list of strings, got {value!r}")
    if not allow_empty and not value:
        raise ConfigError(f"{key!r} in {where} must not be empty")
    return value


def _compile(pattern: str, where: str) -> "re.Pattern[str]":
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"bad regex in {where}: {pattern!r} — {exc}") from exc


def _load_yaml(path: Path, filename: str) -> dict:
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(f"bad yaml in {filename}: {exc}") from exc
    return data or {}


def _load_exclusions(path: Path) -> list:
    # Port of OLD/radar.py::load_exclusions — strip, drop blanks and # comments,
    # lowercase for case-insensitive substring matching downstream.
    exclusions = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        exclusions.append(line.lower())
    return exclusions


def load_config(config_dir: Path) -> Config:
    config_dir = Path(config_dir)
    if not config_dir.is_dir() or not all((config_dir / f).exists() for f in REQUIRED_FILES):
        raise ConfigError(
            f"no config at {config_dir} — copy config.example/ to config/ and edit it "
            "(see config.example/README.md)"
        )

    queries_raw = _load_yaml(config_dir / "queries.yaml", "queries.yaml")
    rules_raw = _load_yaml(config_dir / "rules.yaml", "rules.yaml")
    weights_raw = _load_yaml(config_dir / "weights.yaml", "weights.yaml")
    settings_raw = _load_yaml(config_dir / "settings.yaml", "settings.yaml")

    # --- queries.yaml ---
    queries = _require_list(queries_raw, "searches", "queries.yaml")
    sites = _require_list(queries_raw, "sites", "queries.yaml")
    search_location = _require(queries_raw, "location", "queries.yaml")
    hours_old = _require_int(queries_raw, "hours_old", "queries.yaml")
    results_per_query = _require_int(queries_raw, "results_per_query", "queries.yaml")
    title_keep = _compile(_require(queries_raw, "title_keep", "queries.yaml"), "queries.yaml title_keep")
    title_drop = _compile(_require(queries_raw, "title_drop", "queries.yaml"), "queries.yaml title_drop")

    # --- rules.yaml ---
    comp_floor = _require_int(rules_raw, "comp_floor", "rules.yaml")
    commute_locations = rules_raw.get("commute_locations") or None
    commute_pattern = (
        _compile(commute_locations, "rules.yaml commute_locations") if commute_locations else None
    )

    # `onsite_phrases` is optional and behaves differently absent vs empty, so
    # the key's PRESENCE is what is tested, not its truthiness. Absent means a
    # config written before this rule existed, which should still get the fix,
    # so the engine default applies. Present-and-empty is a deliberate opt-out,
    # the same shape as `commute_locations: ''`.
    if "onsite_phrases" in rules_raw:
        onsite_raw = rules_raw.get("onsite_phrases")
        onsite_pattern = (_compile(onsite_raw, "rules.yaml onsite_phrases")
                          if onsite_raw else None)
    else:
        onsite_pattern = _compile(DEFAULT_ONSITE_PHRASES, "rules.yaml onsite_phrases")

    # Same absent-vs-empty distinction as onsite_phrases above.
    if "hybrid_phrases" in rules_raw:
        hybrid_raw = rules_raw.get("hybrid_phrases")
        hybrid_pattern = (_compile(hybrid_raw, "rules.yaml hybrid_phrases")
                          if hybrid_raw else None)
    else:
        hybrid_pattern = _compile(DEFAULT_HYBRID_PHRASES, "rules.yaml hybrid_phrases")

    # A seniority floor is a personal preference like comp_floor, not generic
    # bug-fix machinery, so an absent block means OFF rather than a default —
    # there is no honest floor to invent for someone who never stated one. Every
    # value is held to the same int-not-bool guard as the rest of the loader.
    seniority_raw = rules_raw.get("seniority") or None
    seniority = None
    if seniority_raw is not None:
        if not isinstance(seniority_raw, dict):
            raise ConfigError(
                f"'seniority' in rules.yaml must be a mapping of min_years, "
                f"penalty and stretch_years, got {seniority_raw!r}")
        seniority = {
            key: _require_int(seniority_raw, key, "rules.yaml seniority")
            for key in ("min_years", "penalty", "stretch_years")
        }

    kill_rules = []
    for idx, rule in enumerate(rules_raw.get("rules") or []):
        name = _require(rule, "name", f"rules.yaml rule #{idx}")
        reason = _require(rule, "reason", f"rules.yaml rule {name!r}")
        pattern_raw = _require(rule, "pattern", f"rules.yaml rule {name!r}")
        pattern = _compile(pattern_raw, f"rules.yaml rule {name!r}")
        kill_rules.append(KillRule(name=name, reason=reason, pattern=pattern))

    # --- weights.yaml ---
    title_tiers = []
    for idx, tier in enumerate(weights_raw.get("title_tiers") or []):
        pattern_raw = _require(tier, "pattern", f"weights.yaml title_tiers #{idx}")
        points = _require_int(tier, "points", f"weights.yaml title_tiers {pattern_raw!r}")
        pattern = _compile(pattern_raw, f"weights.yaml title_tiers {pattern_raw!r}")
        title_tiers.append((pattern, points))

    seniority_pattern_raw = _require(weights_raw, "seniority_pattern", "weights.yaml")
    weights = {
        "comp_target": _require_int(weights_raw, "comp_target", "weights.yaml"),
        "target_comp_pts": _require_int(weights_raw, "target_comp_pts", "weights.yaml"),
        "floor_comp_pts": _require_int(weights_raw, "floor_comp_pts", "weights.yaml"),
        "unlisted_comp_pts": _require_int(weights_raw, "unlisted_comp_pts", "weights.yaml"),
        "fresh_days": _require_int(weights_raw, "fresh_days", "weights.yaml"),
        "fresh_pts": _require_int(weights_raw, "fresh_pts", "weights.yaml"),
        "week_pts": _require_int(weights_raw, "week_pts", "weights.yaml"),
        "old_pts": _require_int(weights_raw, "old_pts", "weights.yaml"),
        "remote_pts": _require_int(weights_raw, "remote_pts", "weights.yaml"),
        "seniority_pattern": _compile(seniority_pattern_raw, "weights.yaml seniority_pattern"),
        "seniority_pts": _require_int(weights_raw, "seniority_pts", "weights.yaml"),
        "default_title_pts": _require_int(weights_raw, "default_title_pts", "weights.yaml"),
    }

    # Optional body-content fit signals (absent means title-only scoring, as before).
    fit_signals = []
    for idx, sig in enumerate(weights_raw.get("fit_signals") or []):
        pattern_raw = _require(sig, "pattern", f"weights.yaml fit_signals #{idx}")
        points = _require_int(sig, "points", f"weights.yaml fit_signals {pattern_raw!r}")
        fit_signals.append((_compile(pattern_raw, f"weights.yaml fit_signals {pattern_raw!r}"), points))
    if fit_signals:
        weights["fit_signals"] = fit_signals
        weights["fit_cap"] = (_require_int(weights_raw, "fit_cap", "weights.yaml")
                              if "fit_cap" in weights_raw else sum(p for _, p in fit_signals))

    # --- settings.yaml ---
    base = config_dir.parent
    output_dir = (base / _require(settings_raw, "output_dir", "settings.yaml")).resolve()
    state_file = (base / _require(settings_raw, "state_file", "settings.yaml")).resolve()
    # The decision ledger lives INSIDE the config directory by convention, like
    # profile.md and unlike every settings-keyed path. Three reasons: it is
    # judgment rather than a path preference; a settings key resolved against
    # config_dir.parent (as they all are) would make config.example's own shipped
    # ledger unreadable under `--config config.example`; and one fewer string a
    # user can mistype into a permanently silent no-op. Absent means nothing has
    # been judged yet, which is the honest day-one state.
    decisions_path = config_dir / "decisions.csv"
    network_dir = config_dir / "network"

    tracker = settings_raw.get("tracker") or None
    tracker_path = (base / tracker).resolve() if tracker else None
    tracker_active_sections = set(_require_list(
        settings_raw, "tracker_active_sections", "settings.yaml", allow_empty=True))
    closed_window_days = _require_int(settings_raw, "closed_window_days", "settings.yaml")
    followup_after_days = _optional_int(settings_raw, "followup_after_days", "settings.yaml", 10)
    archive_dir = (base / _optional_path_str(settings_raw, "archive_dir", "settings.yaml", "./archive")).resolve()

    # --- exclusions.txt ---
    exclusions = _load_exclusions(config_dir / "exclusions.txt")

    return Config(
        queries=queries,
        sites=sites,
        search_location=search_location,
        hours_old=hours_old,
        results_per_query=results_per_query,
        title_keep=title_keep,
        title_drop=title_drop,
        kill_rules=kill_rules,
        comp_floor=comp_floor,
        commute_pattern=commute_pattern,
        onsite_pattern=onsite_pattern,
        hybrid_pattern=hybrid_pattern,
        seniority=seniority,
        title_tiers=title_tiers,
        weights=weights,
        output_dir=output_dir,
        state_file=state_file,
        decisions_path=decisions_path,
        tracker_path=tracker_path,
        tracker_active_sections=tracker_active_sections,
        closed_window_days=closed_window_days,
        followup_after_days=followup_after_days,
        archive_dir=archive_dir,
        exclusions=exclusions,
        network_dir=network_dir,
    )
