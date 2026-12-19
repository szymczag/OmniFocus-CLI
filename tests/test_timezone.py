"""Tests for resolving relative due/defer words in the caller's time zone."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from omnifocus import mcp_server
from omnifocus.dateparse import local_timezone, parse_due
from omnifocus.errors import OFError

# UTC+14 and UTC-11: their calendar dates always differ.
AHEAD = "Pacific/Kiritimati"
BEHIND = "Pacific/Pago_Pago"


def _today(zone: str) -> str:
    return datetime.now(ZoneInfo(zone)).date().isoformat()


class TestLocalTimezone:
    def test_today_and_tomorrow_follow_the_zone(self) -> None:
        with local_timezone(AHEAD):
            ahead = parse_due("today")
        with local_timezone(BEHIND):
            behind = parse_due("tomorrow")
        assert ahead.date().isoformat() == _today(AHEAD)
        assert (ahead.hour, ahead.tzinfo) == (19, ZoneInfo(AHEAD))
        assert behind.date().isoformat() > _today(BEHIND)

    def test_weekday_follows_the_zone(self) -> None:
        with local_timezone(AHEAD):
            monday = parse_due("mon")
        assert monday.weekday() == 0
        assert monday.tzinfo == ZoneInfo(AHEAD)

    def test_explicit_dates_are_unaffected(self) -> None:
        with local_timezone(AHEAD):
            assert parse_due("2026-12-20").isoformat() == "2026-12-20T19:00:00"

    @pytest.mark.parametrize("name", [None, ""])
    def test_no_zone_uses_the_server_zone(self, name: str | None) -> None:
        with local_timezone(name):
            assert parse_due("today").date() == datetime.now().astimezone().date()

    @pytest.mark.parametrize("name", ["Mars/Olympus", "../etc/passwd"])
    def test_unknown_zone_is_rejected(self, name: str) -> None:
        with pytest.raises(OFError, match="Unknown time zone"), local_timezone(name):
            pass  # pragma: no cover - the context manager raises on entry

    def test_zone_is_reset_after_the_block(self) -> None:
        with local_timezone(AHEAD):
            pass
        assert parse_due("today").tzinfo != ZoneInfo(AHEAD)


class TestMcpTimezone:
    def test_date_tools_declare_timezone(self) -> None:
        tools = {tool.name: tool for tool in mcp_server._tool_definitions()}
        for name in ("add_task", "update_task", "add_project", "update_project"):
            assert "timezone" in tools[name].inputSchema["properties"]
        assert "timezone" in tools["add_task"].inputSchema["properties"]["due"]["description"]

    @pytest.mark.asyncio
    async def test_call_resolves_words_in_its_timezone(self) -> None:
        async def handler(args: dict[str, Any]) -> list[Any]:
            return mcp_server._text({"due": parse_due(args["due"]).isoformat()})

        with patch.object(mcp_server, "_handle_add_task", handler):
            out = await mcp_server._dispatch(
                "add_task", {"name": "x", "due": "today", "timezone": AHEAD}
            )
        assert json.loads(out[0].text)["due"].startswith(_today(AHEAD) + "T19:00:00")

    @pytest.mark.asyncio
    async def test_unknown_timezone_is_reported(self) -> None:
        out = await mcp_server._dispatch("add_task", {"name": "x", "timezone": "Mars/Olympus"})
        assert "Unknown time zone" in json.loads(out[0].text)["error"]
