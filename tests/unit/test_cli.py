"""Unit tests for CLI entry points."""

from pathlib import Path

from rss_distill.cli import main


def test_cli_run_once_with_empty_feeds(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = (tmp_path / "app.db").as_posix()
    cfg_path.write_text(
        f"server:\n  db_path: '{db_path}'\nfeeds: []\n",
        encoding="utf-8",
    )
    exit_code = main(["run-once", "--config", str(cfg_path)])
    assert exit_code == 0


def test_cli_llm_check_missing_key_returns_nonzero(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "llm:\n"
        "  models:\n"
        "    fast:\n"
        "      provider: gemini\n"
        "      model: gemini-3.8-flash\n"
        "      api_key_env: MISSING_TEST_KEY_123\n",
        encoding="utf-8",
    )
    exit_code = main(["llm-check", "--config", str(cfg_path)])
    assert exit_code == 1


def test_cli_step_by_step_with_date_and_output(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    custom_db = tmp_path / "custom.db"
    out_fetch = tmp_path / "01_fetch.json"
    out_extract = tmp_path / "02_extract.json"
    out_rank = tmp_path / "02b_rank.json"
    out_compress = tmp_path / "03_compress.json"
    cfg_path.write_text(
        "llm:\n  enabled: false\nfeeds: []\n",
        encoding="utf-8",
    )
    # --output with .db overrides SQLite DB path
    assert (
        main(
            ["fetch", "--config", str(cfg_path), "--date", "2026-11-18", "--output", str(custom_db)]
        )
        == 0
    )
    assert custom_db.exists()

    # --db + --output .json writes stage snapshots to disk
    assert (
        main(
            [
                "fetch",
                "--config",
                str(cfg_path),
                "--date",
                "2026-11-18",
                "--db",
                str(custom_db),
                "--output",
                str(out_fetch),
            ]
        )
        == 0
    )
    assert out_fetch.exists()

    assert (
        main(
            [
                "extract",
                "--config",
                str(cfg_path),
                "--date",
                "2026-11-18",
                "--db",
                str(custom_db),
                "--output",
                str(out_extract),
            ]
        )
        == 0
    )
    assert out_extract.exists()

    assert (
        main(
            [
                "rank",
                "--config",
                str(cfg_path),
                "--date",
                "2026-11-18",
                "--db",
                str(custom_db),
                "--output",
                str(out_rank),
            ]
        )
        == 0
    )
    assert out_rank.exists()

    assert (
        main(
            [
                "compress",
                "--config",
                str(cfg_path),
                "--date",
                "2026-11-18",
                "--db",
                str(custom_db),
                "--output",
                str(out_compress),
            ]
        )
        == 0
    )
    assert out_compress.exists()
