"""Unit tests for schema-driven settings, config bootstrap, and backup rotation."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from rss_distill.config import AppConfig, ensure_config_file, load_config, save_config
from rss_distill.settings_schema import apply_form_updates, get_config_value, get_section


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
