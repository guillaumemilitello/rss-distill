"""Declarative, schema-driven Settings UI sections and form binding."""

from collections.abc import Mapping
from typing import Any

from rss_distill.config import AppConfig
from rss_distill.core.distillation_validation import ARTICLE_DISTILL_SYSTEM, TRIAGE_SYSTEM
from rss_distill.domain import SettingField, SettingSection, UserRole

SETTINGS_SECTIONS: tuple[SettingSection, ...] = (
    SettingSection(
        id="feeds",
        title="Feeds",
        nav_label="Feeds",
        kind="feeds",
    ),
    SettingSection(
        id="rules",
        title="Global Filters",
        nav_label="Global Filters",
        fields=[
            SettingField(
                name="blocked_regex",
                config_path="filters.blocked_regex",
                label="Global Blocked Regex (one per line)",
                kind="lines",
                rows=3,
            ),
            SettingField(
                name="blocked_keywords",
                config_path="filters.blocked_keywords",
                label="Global Blocked Keywords (one per line)",
                kind="lines",
                rows=3,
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
                label="Enable AI distillation (uncheck for passthrough)",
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
                name="distill_chunk_size",
                config_path="llm.distill_chunk_size",
                label="LLM batch chunk size",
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
                name="distill_system_prompt",
                config_path="llm.distill_system_prompt",
                label="LLM Distill System Prompt",
                kind="textarea",
                rows=8,
                default_placeholder=ARTICLE_DISTILL_SYSTEM,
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
                label="Default refresh interval (minutes, 0 = manual)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="on_demand_processing",
                config_path="reader.on_demand_processing",
                label="Default to on-demand extract & AI distill (fetch-only)",
                kind="checkbox",
            ),
            SettingField(
                name="max_age_hours",
                config_path="reader.max_age_hours",
                label="Default max article age (hours)",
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
                label="Default bootstrap items/feed",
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
        id="appearance",
        title="Appearance",
        nav_label="Appearance",
        kind="appearance",
    ),
    SettingSection(
        id="system",
        title="Retention & Logging",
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
                label="Prune article text/images after (days, 0 = off)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="delete_articles_after_days",
                config_path="retention.delete_articles_after_days",
                label="Delete old article rows after (days, 0 = keep forever)",
                kind="number",
                min_value=0,
            ),
            SettingField(
                name="cleanup_interval_hours",
                config_path="retention.cleanup_interval_hours",
                label="Scheduled DB cleanup interval (hours, 0 = off)",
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
            SettingField(
                name="require_mfa",
                config_path="auth.require_mfa",
                label="Require 2FA (TOTP or Passkey) for all users",
                kind="checkbox",
            ),
            SettingField(
                name="public_origin",
                config_path="auth.public_origin",
                label="Public HTTPS Origin (for Passkeys & invites)",
                kind="text",
            ),
        ],
    ),
    SettingSection(
        id="backups",
        title="Config Backups",
        nav_label="Config Backups",
        kind="backups",
    ),
    SettingSection(
        id="diagnostics",
        title="Diagnostics",
        nav_label="Diagnostics",
        kind="diagnostics",
    ),
    SettingSection(
        id="security",
        title="Account & Security",
        nav_label="Account & Security",
        kind="security",
    ),
    SettingSection(
        id="users",
        title="Users & Invites",
        nav_label="Users & Invites",
        kind="users",
    ),
)

_SECTIONS_BY_ID: dict[str, SettingSection] = {sec.id: sec for sec in SETTINGS_SECTIONS}


def sections_for_role(role: UserRole | None) -> list[SettingSection]:
    """Return Settings sections visible to the given role."""
    if role == "user":
        return [sec for sec in SETTINGS_SECTIONS if sec.id in {"appearance", "security"}]
    return list(SETTINGS_SECTIONS)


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
    return AppConfig.model_validate(dump)


def apply_articles_settings_updates(
    config: AppConfig,
    values: Mapping[str, Any],
) -> AppConfig:
    """Apply reader articles UI settings updates to AppConfig and validate."""
    dump = config.model_dump()
    reader_dump = dict(dump["reader"])
    for key in (
        "show_article_preview",
        "auto_mark_read_mode",
        "auto_mark_read_delay_seconds",
        "mobile_after_mark_read",
        "share_button_action",
    ):
        if key in values:
            reader_dump[key] = values[key]
    dump["reader"] = reader_dump
    return AppConfig.model_validate(dump)
