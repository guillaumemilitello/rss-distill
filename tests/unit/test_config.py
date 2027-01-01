"""Unit tests for configuration loading and validation."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from rss_distill.config import AppConfig, load_config, save_config


def test_load_example_config() -> None:
    cfg = load_config(Path("config/config.example.yaml"))
    assert cfg.server.port == 8080
    assert cfg.llm.orchestration == "multi_stage"
    assert len(cfg.feeds) == 2


def test_config_rejects_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        AppConfig(unknown_key="nope")  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://example.com/feed.xml",
        "not-a-url",
        "http://",
    ],
)
def test_config_rejects_bad_feed_urls(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        AppConfig(feeds=[{"name": "Bad", "url": bad_url}])


def test_config_rejects_duplicate_feed_urls() -> None:
    with pytest.raises(ValidationError):
        AppConfig(
            feeds=[
                {"name": "A", "url": "https://example.com/rss"},
                {"name": "B", "url": "https://example.com/rss"},
            ]
        )


def test_config_rejects_unknown_provider() -> None:
    with pytest.raises(ValidationError, match="Unknown LLM provider"):
        AppConfig(
            llm={
                "models": {
                    "fast": {"provider": "unknown_ai", "model": "x"},
                }
            }
        )


def test_config_rejects_unknown_routing_profile() -> None:
    with pytest.raises(ValidationError, match="unknown model profile"):
        AppConfig(
            llm={
                "models": {},
                "routing": {"triage": ["missing"]},
            }
        )


def test_config_rejects_unknown_extraction_strategy() -> None:
    with pytest.raises(ValidationError, match="Unknown extraction strategy"):
        AppConfig(extraction={"strategies": ["magic_ai"]})


def test_config_rejects_unknown_dedupe_strategy() -> None:
    with pytest.raises(ValidationError, match="Unknown dedupe strategy"):
        AppConfig(dedupe={"strategy": "magic"})


def test_config_rejects_invalid_blocked_regex() -> None:
    with pytest.raises(ValidationError, match="Invalid regex"):
        AppConfig(filters={"blocked_regex": ["[unclosed"]})


def test_save_config_writes_and_backs_up_history(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg1 = AppConfig(reader={"title": "First"})
    assert save_config(cfg1, cfg_path) is None
    assert cfg_path.exists()

    cfg2 = AppConfig(reader={"title": "Second"})
    backup = save_config(cfg2, cfg_path)
    assert backup is not None
    assert backup.exists()
    assert load_config(cfg_path).reader.title == "Second"


def test_env_var_overrides_yaml_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("server:\n  db_path: 'from_yaml.db'\n", encoding="utf-8")
    monkeypatch.setenv("RSS_DISTILL__SERVER__DB_PATH", "from_env.db")
    cfg = load_config(cfg_path)
    assert cfg.server.db_path == "from_env.db"


def test_feed_blocked_regex_validation() -> None:
    cfg = AppConfig.model_validate(
        {
            "feeds": [
                {
                    "name": "Tech",
                    "url": "https://example.com/feed.xml",
                    "blocked_regex": [r"^Sponsored:", r"\bDeal\b"],
                }
            ]
        }
    )
    assert cfg.feeds[0].blocked_regex == [r"^Sponsored:", r"\bDeal\b"]

    with pytest.raises(ValidationError, match="Invalid feed blocked_regex"):
        AppConfig.model_validate(
            {
                "feeds": [
                    {
                        "name": "Tech",
                        "url": "https://example.com/feed.xml",
                        "blocked_regex": ["[unclosed"],
                    }
                ]
            }
        )


def test_retention_config_defaults_and_bounds() -> None:
    cfg = AppConfig()
    assert cfg.retention.prune_text_after_days == 30
    assert cfg.retention.delete_articles_after_days == 90
    assert cfg.retention.cleanup_interval_hours == 24

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"retention": {"delete_articles_after_days": -1}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"retention": {"cleanup_interval_hours": -1}})


def test_reader_ux_settings_defaults_and_bounds() -> None:
    cfg = AppConfig()
    assert cfg.reader.show_article_preview is False
    assert cfg.reader.auto_mark_read_mode == "tldr_and_timer"
    assert cfg.reader.auto_mark_read_delay_seconds == 3
    assert cfg.reader.mobile_after_mark_read == "back_to_list"
    assert cfg.reader.share_button_action == "share"

    enabled = AppConfig.model_validate({"reader": {"show_article_preview": True}})
    assert enabled.reader.show_article_preview is True

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"reader": {"auto_mark_read_mode": "invalid"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"reader": {"auto_mark_read_delay_seconds": -1}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"reader": {"auto_mark_read_delay_seconds": 121}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"reader": {"mobile_after_mark_read": "invalid"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"reader": {"share_button_action": "invalid"}})


def test_load_config_migrates_legacy_compress_keys_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = tmp_path / "legacy.yaml"
    cfg_path.write_text(
        "llm:\n"
        "  enabled: true\n"
        "  orchestration: single_pass\n"
        "  compress_chunk_size: 7\n"
        "  compress_system_prompt: 'Be brief'\n"
        "  models:\n"
        "    fast:\n"
        "      provider: fake\n"
        "      model: fake-model\n"
        "  routing:\n"
        "    compress: ['fast']\n"
        "services:\n"
        "  compress_port: 50099\n"
        "feeds:\n"
        "  - name: Tech\n"
        "    url: https://example.com/feed.xml\n"
        "    processing_mode: compress\n"
        "    compress_provider: fake\n"
        "    compress_model: fake-v2\n"
        "    compress_prompt: 'Feed brief'\n"
        "scheduler:\n"
        "  jobs:\n"
        "    - name: nightly\n"
        "      interval_minutes: 60\n"
        "      stages: ['fetch', 'compress']\n",
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        cfg = load_config(cfg_path)
    assert cfg.llm.distill_chunk_size == 7
    assert cfg.llm.distill_system_prompt == "Be brief"
    assert cfg.llm.routing.distill == ["fast"]
    assert cfg.services.distill_port == 50099
    assert cfg.feeds[0].processing_mode == "distill"
    assert cfg.feeds[0].distill_provider == "fake"
    assert cfg.feeds[0].distill_model == "fake-v2"
    assert cfg.feeds[0].distill_prompt == "Feed brief"
    assert cfg.scheduler.jobs[0].stages == ["fetch", "distill"]
    assert "Migrated legacy config keys" in caplog.text


def test_load_config_still_rejects_unknown_yaml_keys(tmp_path: Path) -> None:
    cfg_path = tmp_path / "unknown.yaml"
    cfg_path.write_text("totally_unknown_key: 123\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(cfg_path)
