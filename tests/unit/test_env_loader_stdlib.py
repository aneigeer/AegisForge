"""OPT-01A 回归：python-dotenv 缺失时共享加载器仍以纯标准库读取 .env。

CI 容器只装 ``pip install -e ".[dev]"``（不含 python-dotenv），
bootstrap_mysql/bootstrap_auth/bootstrap_pg_lab 统一走 scripts._env_helper。
本测试直接驱动 stdlib 回退函数，验证 KEY=VALUE / export 前缀 / 引号 /
注释 / 不覆盖已有变量等行为，禁止打印任何键值。
"""

from __future__ import annotations

import os

from scripts._env_helper import _load_dotenv_stdlib


def test_stdlib_loader_parses_env_and_respects_existing(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# 注释行",
                "DG_TEST_KEY=value123",
                'DG_TEST_QUOTED="quoted_value"',
                "export DG_TEST_EXPORT=exported",
                "NO_EQUALS_LINE",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("DG_TEST_KEY", raising=False)
    monkeypatch.delenv("DG_TEST_QUOTED", raising=False)
    monkeypatch.delenv("DG_TEST_EXPORT", raising=False)
    monkeypatch.setenv("DG_TEST_KEEP", "original")

    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "\nDG_TEST_KEEP=should_not_override\n",
        encoding="utf-8",
    )

    changed = _load_dotenv_stdlib(env_file)
    assert changed is True
    assert os.environ["DG_TEST_KEY"] == "value123"
    assert os.environ["DG_TEST_QUOTED"] == "quoted_value"
    assert os.environ["DG_TEST_EXPORT"] == "exported"
    assert os.environ["DG_TEST_KEEP"] == "original"  # 不覆盖已有变量
    assert "NO_EQUALS_LINE" not in os.environ


def test_stdlib_loader_missing_file_returns_false(tmp_path) -> None:
    assert _load_dotenv_stdlib(tmp_path / "not-exist.env") is False
