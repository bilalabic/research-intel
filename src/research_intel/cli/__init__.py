"""Pluggable CLI router and subcommands for Research Intelligence Kit (`ri`)."""

from __future__ import annotations

from research_intel.cli.app import GLOBAL_PARENT_PARSER, build_parser, main

__all__ = ["GLOBAL_PARENT_PARSER", "build_parser", "main"]
