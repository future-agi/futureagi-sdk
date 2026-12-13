"""Verify `futureagi` CLI help names the target service and credentials."""

from __future__ import annotations

from fi._cli.main import build_parser


def test_root_help_names_futureagi_service_and_credentials() -> None:
    text = build_parser().format_help()
    assert "Future AGI" in text
    assert "FI_API_KEY" in text
    assert "FI_SECRET_KEY" in text
    assert "FI_BASE_URL" in text


def test_sandbox_help_names_futureagi_service_and_credentials() -> None:
    parser = build_parser()
    subparsers_actions = [a for a in parser._actions if getattr(a, "choices", None)]
    assert subparsers_actions, "expected subparsers on futureagi CLI"
    sandbox_parser = subparsers_actions[0].choices["sandbox"]
    text = sandbox_parser.format_help()
    assert "Future AGI" in text
    assert "FI_API_KEY" in text
    assert "FI_SECRET_KEY" in text
    assert "FI_BASE_URL" in text
