"""FIX-01C：NO_PROXY 自动清洗单元测试。"""

from __future__ import annotations

from core.security.env_sanitize import sanitize_no_proxy


def test_sanitize_drops_bracket_loopback_and_appends_bare() -> None:
    assert sanitize_no_proxy("localhost,[::1],127.0.0.1") == "localhost,127.0.0.1,::1"


def test_sanitize_keeps_bare_loopback_without_duplicate() -> None:
    assert sanitize_no_proxy("localhost,::1,[::1]") == "localhost,::1"


def test_sanitize_only_bracket_loopback_becomes_bare() -> None:
    assert sanitize_no_proxy("[::1]") == "::1"


def test_sanitize_empty_returns_empty() -> None:
    assert sanitize_no_proxy("") == ""


def test_sanitize_trims_and_drops_blank_items() -> None:
    assert sanitize_no_proxy("  example.com , , [::1] , ") == "example.com,::1"


def test_sanitize_is_idempotent() -> None:
    once = sanitize_no_proxy("localhost,[::1],10.0.0.1")
    assert sanitize_no_proxy(once) == once