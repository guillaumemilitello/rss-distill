"""Declarative, schema-driven Settings UI sections and form binding."""

from collections.abc import Mapping
from typing import Any

from rss_distill.config import AppConfig
from rss_distill.core.compression_validation import COMPRESS_SYSTEM, TRIAGE_SYSTEM
from rss_distill.domain import SettingField, SettingSection

SETTINGS_SECTIONS: tuple[SettingSection, ...] = (
    SettingSection(
        id="feeds",
        title="Feeds",
        nav_label="Feeds",
        kind="feeds",
    ),
    SettingSection(
        id="rules",
        title="Topic Rules & Ranking (4-Tier Regex)",
        nav_label="Topic Rules & Ranking",
        fields=[
            SettingField(
                name="coverage_weight",
                config_path="ranking.coverage_weight",
                label="Coverage weight",
                kind="float",
                min_value=0,
                step=0.5,
            ),
            SettingField(
                name="more_weight",
                config_path="ranking.more_weight",
                label="More weight (+)",
                kind="float",
                min_value=0,
                step=0.5,
            ),
            SettingField(
                name="less_weight",
                config_path="ranking.less_weight",
                label="Less weight (-)",
                kind="float",
                min_value=0,
                step=0.5,
            ),
            SettingField(
                name="lead_score_threshold",
                config_path="ranking.lead_score_threshold",
                label="Lead score threshold",
                kind="float",
                min_value=0,
                step=0.5,
            ),
            SettingField(
                name="always_regex",
                config_path="filters.always_regex",
                label="Always Regex (pinned top priority, one per line)",
                kind="lines",
                rows=3,
            ),
            SettingField(
                name="more_regex",
                config_path="filters.more_regex",
                label="More Regex (boost priority, one per line)",
                kind="lines",
                rows=3,
                sync_paths=["filters.interest_regex"],
            ),
            SettingField(
                name="less_regex",
                config_path="filters.less_regex",
                label="Less Regex (demote to quick hit, one per line)",
                kind="lines",
                rows=3,
            ),
            SettingField(
                name="never_regex",
                config_path="filters.never_regex",
                label="Never Regex (drop completely, one per line)",
                kind="lines",
                rows=3,
                sync_paths=["filters.blocked_regex"],
            ),
            SettingField(
                name="blocked_keywords",
                config_path="filters.blocked_keywords",
                label="Blocked Keywords (one per line)",
                kind="lines",
                rows=2,
            ),
        ],
    ),
    SettingSection(
        id="llm",
        title="Prompts & LLM",
        nav_label="Prompts & LLM",
        fields=[
            SettingField(
                name="enabled",
                config_path="llm.enabled",
                label="Enable AI compression (uncheck for passthrough)",
                kind="checkbox",
            ),
            SettingField(
                name="orchestration",
                config_path="llm.orchestration",
                label="Orchestration",
                kind="select",
                options=["multi_stage", "single_pass", "passthrough"],
            ),
            SettingField(
                name="compress_chunk_size",
                config_path="llm.compress_chunk_size",
                label="Compress chunk size",
                kind="number",
                min_value=1,
            ),
            SettingField(
                name="daily_input_token_budget",
                config_path="llm.daily_input_token_budget",
                label="Daily input token budget (0 = unlimited)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="triage_system_prompt",
                config_path="llm.triage_system_prompt",
                label="Triage System Prompt",
                kind="textarea",
                rows=4,
                default_placeholder=TRIAGE_SYSTEM,
            ),
            SettingField(
                name="compress_system_prompt",
                config_path="llm.compress_system_prompt",
                label="Compress System Prompt",
                kind="textarea",
                rows=4,
                default_placeholder=COMPRESS_SYSTEM,
            ),
        ],
    ),
    SettingSection(
        id="reader",
        title="Reader, Schedule & Dedupe",
        nav_label="Reader & Schedule",
        fields=[
            SettingField(
                name="title",
                config_path="reader.title",
                label="Site Title",
                kind="text",
                required=True,
            ),
            SettingField(
                name="output_language",
                config_path="reader.output_language",
                label="Output Language",
                kind="text",
                required=True,
            ),
            SettingField(
                name="refresh_interval_minutes",
                config_path="reader.refresh_interval_minutes",
                label="Refresh interval (minutes, 0 = manual)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="on_demand_processing",
                config_path="reader.on_demand_processing",
                label="On-demand extract & compress (fetch-only schedule)",
                kind="checkbox",
            ),
            SettingField(
                name="max_age_hours",
                config_path="reader.max_age_hours",
                label="Max article age (hours)",
                kind="number",
                min_value=1,
            ),
            SettingField(
                name="max_issues_retained",
                config_path="reader.max_issues_retained",
                label="Issues Retained (max history)",
                kind="number",
                min_value=1,
                max_value=200,
            ),
            SettingField(
                name="bootstrap_items_per_feed",
                config_path="reader.bootstrap_items_per_feed",
                label="Bootstrap items/feed",
                kind="number",
                min_value=1,
            ),
            SettingField(
                name="max_articles_per_batch",
                config_path="reader.max_articles_per_batch",
                label="Max articles/batch",
                kind="number",
                min_value=1,
            ),
            SettingField(
                name="title_similarity_threshold",
                config_path="dedupe.title_similarity_threshold",
                label="Dedupe similarity (0.0-1.0)",
                kind="float",
                min_value=0,
                max_value=1,
                step=0.05,
            ),
            SettingField(
                name="recent_window_hours",
                config_path="dedupe.recent_window_hours",
                label="Recent window (hours)",
                kind="number",
                min_value=1,
            ),
        ],
    ),
    SettingSection(
        id="system",
        title="Retention & Logging (NAS)",
        nav_label="Retention & Logging",
        fields=[
            SettingField(
                name="level",
                config_path="logging.level",
                label="Log level (applied live)",
                kind="select",
                options=["DEBUG", "INFO", "WARNING", "ERROR"],
            ),
            SettingField(
                name="max_bytes",
                config_path="logging.max_bytes",
                label="Max log file size (bytes)",
                kind="number",
                min_value=100000,
            ),
            SettingField(
                name="backup_count",
                config_path="logging.backup_count",
                label="Rotated log files kept",
                kind="number",
                min_value=0,
                max_value=20,
            ),
            SettingField(
                name="prune_text_after_days",
                config_path="retention.prune_text_after_days",
                label="Prune article text after (days, 0 = off)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="max_runs_retained",
                config_path="retention.max_runs_retained",
                label="Run history rows retained",
                kind="number",
                min_value=10,
            ),
            SettingField(
                name="max_config_backups",
                config_path="retention.max_config_backups",
                label="Config backups retained",
                kind="number",
                min_value=1,
                max_value=200,
            ),
        ],
    ),
    SettingSection(
        id="backups",
        title="Config Backups",
        nav_label="Config Backups",
        kind="backups",
    ),
)

_SECTIONS_BY_ID: dict[str, SettingSection] = {sec.id: sec for sec in SETTINGS_SECTIONS}


def get_section(section_id: str) -> SettingSection:
    """Return a SettingSection by id, defaulting to 'feeds'."""
    return _SECTIONS_BY_ID.get(section_id, SETTINGS_SECTIONS[0])


def get_config_value(config: AppConfig, dotted_path: str) -> Any:
    """Read a nested attribute from AppConfig using a dotted path."""
    obj: Any = config
    for part in dotted_path.split("."):
        obj = getattr(obj, part)
    return obj


def _set_nested(dump: dict[str, Any], dotted_path: str, value: Any) -> None:
    parts = dotted_path.split(".")
    cur = dump
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _coerce_field(field: SettingField, raw: str | None) -> Any:
    if field.kind == "checkbox":
        return raw is not None and raw.strip().lower() not in {"", "0", "false", "off"}
    text = (raw or "").strip()
    if field.kind == "number":
        return int(text)
    if field.kind == "float":
        return float(text)
    if field.kind == "lines":
        return [line.strip() for line in (raw or "").splitlines() if line.strip()]
    return text


def apply_form_updates(
    config: AppConfig,
    form: Mapping[str, str],
    *,
    section_id: str | None = None,
) -> AppConfig:
    """Apply form values to AppConfig using the declarative settings schema."""
    dump = config.model_dump()
    if section_id and section_id in _SECTIONS_BY_ID:
        target_fields = _SECTIONS_BY_ID[section_id].fields
        for field in target_fields:
            if field.kind != "checkbox" and field.name not in form:
                continue
            val = _coerce_field(field, form.get(field.name))
            _set_nested(dump, field.config_path, val)
            for sync_path in field.sync_paths:
                _set_nested(dump, sync_path, val)
    else:
        for sec in SETTINGS_SECTIONS:
            for field in sec.fields:
                if field.name not in form:
                    continue
                val = _coerce_field(field, form.get(field.name))
                _set_nested(dump, field.config_path, val)
                for sync_path in field.sync_paths:
                    _set_nested(dump, sync_path, val)
        if "blocked_regex" in form and "never_regex" not in form:
            rx = [line.strip() for line in form["blocked_regex"].splitlines() if line.strip()]
            _set_nested(dump, "filters.never_regex", rx)
            _set_nested(dump, "filters.blocked_regex", rx)
    return AppConfig.model_validate(dump)
