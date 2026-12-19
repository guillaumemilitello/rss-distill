"""Unit tests for schema-driven settings, config bootstrap, and backup rotation."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from rss_distill.config import AppConfig, ensure_config_file, load_config, save_config
from rss_distill.settings_schema import (
    apply_articles_settings_updates,
    apply_form_updates,
    get_config_value,
    get_section,
    sections_for_role,
)


def test_apply_form_updates_for_system_and_reader_sections() -> None:
    cfg = AppConfig()
    updated = apply_form_updates(
        cfg,
        {
            "level": "DEBUG",
            "max_bytes": "2000000",
            "backup_count": "5",
            "prune_text_after_days": "14",
            "max_runs_retained": "50",
            "max_config_backups": "10",
        },
        section_id="system",
    )
    assert updated.logging.level == "DEBUG"
    assert updated.retention.prune_text_after_days == 14
    assert get_config_value(updated, "retention.max_runs_retained") == 50
    assert get_section("unknown_xyz").id == "feeds"
    assert get_section("appearance").kind == "appearance"
    assert get_section("diagnostics").kind == "diagnostics"
    assert [sec.id for sec in sections_for_role("user")] == ["appearance", "security"]

    reader_updated = apply_form_updates(
        cfg,
        {
            "title": "Custom Reader",
            "output_language": "fr",
            "refresh_interval_minutes": "15",
            "on_demand_processing": "on",
        },
        section_id="reader",
    )
    assert reader_updated.reader.title == "Custom Reader"
    assert reader_updated.reader.output_language == "fr"
    assert reader_updated.reader.refresh_interval_minutes == 15
    assert reader_updated.reader.on_demand_processing is True

    reader_unchecked = apply_form_updates(reader_updated, {}, section_id="reader")
    assert reader_unchecked.reader.on_demand_processing is False

    articles_updated = apply_articles_settings_updates(
        cfg,
        {
            "show_article_preview": True,
            "auto_mark_read_mode": "timer",
            "auto_mark_read_delay_seconds": 5,
            "mobile_after_mark_read": "next_article",
            "share_button_action": "copy",
        },
    )
    assert articles_updated.reader.show_article_preview is True
    assert articles_updated.reader.auto_mark_read_mode == "timer"
    assert articles_updated.reader.auto_mark_read_delay_seconds == 5
    assert articles_updated.reader.mobile_after_mark_read == "next_article"
    assert articles_updated.reader.share_button_action == "copy"

    articles_disabled = apply_articles_settings_updates(
        articles_updated, {"show_article_preview": False}
    )
    assert articles_disabled.reader.show_article_preview is False


def test_ensure_config_file_and_backup_rotation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    created = ensure_config_file(cfg_path)
    assert created.exists()
    loaded = load_config(cfg_path)

    base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    cfg = loaded.model_copy(
        update={"retention": loaded.retention.model_copy(update={"max_config_backups": 2})}
    )
    for i in range(4):
        save_config(cfg, cfg_path, now=base + timedelta(minutes=i))

    backups = list((tmp_path / "history").glob("config.*.yaml"))
    assert len(backups) == 2
