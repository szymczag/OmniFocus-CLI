"""MCP server for OmniFocus CLI.

Exposes OmniFocus task management as MCP tools consumable by Claude.
Runs over stdio transport (suitable for ``podman run --rm -i``).

Tools
-----
``list_tasks``      Filter active tasks by inbox/today/flagged/project/due.
``search_tasks``    Fuzzy search tasks by name.
``get_task``        Retrieve a single task by id.
``add_task``        Create a new task.
``complete_task``   Mark a task as completed.
``update_task``     Update task fields and state.
``get_project``     Retrieve a single project by id.
``add_project``     Create a new project.
``update_project``  Update a project.
``complete_project`` Mark a project completed.
``list_projects``   List projects (optionally filtered by status).
``list_projects_for_review`` List projects that are due for review.
``mark_project_reviewed`` Stamp a project as reviewed.
``list_folders``    List all folders.
``get_folder``      Retrieve a single folder by id.
``get_folder_tree`` Return the nested folder/project tree.
``add_folder``      Create a new folder.
``update_folder``   Update a folder.
``drop_folder``     Drop a folder.
``list_tags``       List all tags.
``get_tag``         Retrieve a single tag by id.
``add_tag``         Create a new tag.
``update_tag``      Update a tag.
``drop_tag``        Drop a tag.
``sync_now``        Trigger a full WebDAV sync.

Usage::

    # Native Python entry point
    of-mcp

    # Container default: MCP server mode (stdin/stdout)
    podman run --rm -i of

    # Explicit container MCP mode
    podman run --rm -i of mcp

    # In Claude MCP config (settings.json):
    {
      "mcpServers": {
        "omnifocus": {
          "command": "podman",
          "args": ["run", "--rm", "-i",
                   "-e", "OF_WEBDAV_URL",
                   "-e", "OF_WEBDAV_USER",
                   "-e", "OF_WEBDAV_PASS",
                   "-e", "OF_ENCRYPTION_PASSPHRASE",
                   "of:latest"]
        }
      }
    }
"""

from __future__ import annotations

__author__ = "Maciej Szymczak <maciej@szymczak.at>"

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, cast

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from omnifocus.api_common import (
    folder_summary,
    parse_optional_date,
    parse_optional_utc_datetime,
    project_review_sort_key,
    project_summary,
    serialise_json,
    tag_summary,
    task_summary,
    validate_folder_parent_change,
    validate_tag_parent_change,
)
from omnifocus.api_service import StoreBackedApiService
from omnifocus.dateparse import local_timezone
from omnifocus.errors import OFError
from omnifocus.fuzzy import find_tasks
from omnifocus.mcp_schemas import LIST_RESULT_KEYS, OUTPUT_SCHEMAS
from omnifocus.models import OFModel
from omnifocus.store import OFocusStore

# ---------------------------------------------------------------------------
# Server instance
# ---------------------------------------------------------------------------

server: Server = Server("omnifocus")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _serialise(obj: Any) -> Any:
    """Recursively serialise an object to a JSON-safe form."""
    return serialise_json(obj)


def _text(data: Any) -> list[TextContent]:
    """Wrap any JSON-serialisable data as a list of MCP TextContent."""
    return [
        TextContent(
            type="text",
            text=json.dumps(_serialise(data), ensure_ascii=False, indent=2),
        )
    ]


async def _service_text(coro: Awaitable[Any]) -> list[TextContent]:
    """Convert service results and service-layer errors into MCP text payloads."""
    try:
        return _text(await coro)
    except OFError as exc:
        return _text({"error": str(exc)})


# Due and defer dates are floating local times in OmniFocus: the stored digits
# are shown as they are on every device, with no time zone.
_LOCAL_DATE_INPUT = (
    "{what} as local wall-clock time without offset, YYYY-MM-DDTHH:MM:SS: stored as "
    "written, the way times show in the OmniFocus app. An offset or Z is dropped, "
    "not converted, so send the user's local time, not UTC. Also accepted: "
    "YYYY-MM-DD (19:00), and today, tomorrow, mon-sun (19:00), counted in `timezone` "
    "if given, else the server's time zone (UTC){clear}"
)
_DUE_INPUT = _LOCAL_DATE_INPUT.format(what="Due date", clear=".")
_DEFER_INPUT = _LOCAL_DATE_INPUT.format(what="Defer date", clear=".")
_DUE_UPDATE = _LOCAL_DATE_INPUT.format(what="Due date", clear="; empty string clears it.")
_DEFER_UPDATE = _LOCAL_DATE_INPUT.format(what="Defer date", clear="; empty string clears it.")
_TIMEZONE_INPUT = {
    "type": "string",
    "description": (
        "The user's current IANA time zone, e.g. Europe/Belgrade, for today, tomorrow "
        "and mon-sun in due/defer. Pass it whenever you use those words; the user "
        "travels, so take it from their current context, not from earlier calls."
    ),
}


async def _load_model(force: bool = False) -> OFModel:
    """Load the current OFModel via the store."""
    async with OFocusStore.from_env() as store:
        return await store.load(force_refresh=force)


def _service() -> StoreBackedApiService:
    """Return a store-backed service using MCP-local loader/store hooks."""
    return StoreBackedApiService(load_model=_load_model, store_factory=OFocusStore.from_env)


# ---------------------------------------------------------------------------
# Tool: list_tasks
# ---------------------------------------------------------------------------


@server.list_tools()  # type: ignore[no-untyped-call, untyped-decorator]
async def list_tools() -> list[Tool]:
    """Return the list of all MCP tools provided by this server, with output schemas."""
    return [
        tool.model_copy(update={"outputSchema": OUTPUT_SCHEMAS[tool.name]})
        for tool in _tool_definitions()
    ]


_TASK_ID = "Task ID: the `id` field of list_tasks/search_tasks/get_task, or `task_id` from add_task"
_PROJECT_ID = (
    "Project ID: the `id` field of list_projects/get_project, or `project_id` from add_project"
)
_FOLDER_ID = "Folder ID: the `id` field of list_folders/get_folder, or `folder_id` from add_folder"
_TAG_ID = "Tag ID: the `id` field of list_tags/get_tag, or `tag_id` from add_tag"


def _tool_definitions() -> list[Tool]:
    return [
        Tool(
            name="list_tasks",
            description=(
                "List active OmniFocus tasks. "
                "Optionally filter by inbox, today (due today or overdue), "
                "flagged, project name (substring), or tasks with a due date."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "inbox": {"type": "boolean", "description": "Inbox tasks only"},
                    "today": {"type": "boolean", "description": "Due today or overdue"},
                    "flagged": {"type": "boolean", "description": "Flagged tasks only"},
                    "due": {"type": "boolean", "description": "Tasks with any due date"},
                    "no_due": {"type": "boolean", "description": "Tasks with no due date"},
                    "no_defer": {"type": "boolean", "description": "Tasks with no defer date"},
                    "available": {
                        "type": "boolean",
                        "description": "Available now (no defer date or defer date reached)",
                    },
                    "overdue": {"type": "boolean", "description": "Due date in the past"},
                    "has_project": {
                        "type": "boolean",
                        "description": "Tasks assigned to a project (excludes inbox)",
                    },
                    "project": {"type": "string", "description": "Project name substring"},
                    "project_status": {
                        "type": "string",
                        "enum": ["active", "inactive", "all"],
                        "description": (
                            "Filter by containing project status (default all). "
                            "'active' also keeps inbox/loose tasks."
                        ),
                    },
                    "tag": {"type": "string", "description": "Tag name substring"},
                    "tag_id": {"type": "string", "description": "Exact " + _TAG_ID},
                    "limit": {"type": "integer", "description": "Max tasks to return (default 50)"},
                },
            },
        ),
        Tool(
            name="search_tasks",
            description="Fuzzy search tasks by name or ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {"type": "integer", "description": "Max results (default 10)"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_task",
            description="Get a single task by its OmniFocus ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": _TASK_ID},
                },
                "required": ["task_id"],
            },
        ),
        Tool(
            name="add_task",
            description="Create a new OmniFocus task.",
            inputSchema={
                "type": "object",
                "properties": {
                    "timezone": _TIMEZONE_INPUT,
                    "name": {"type": "string", "description": "Task name"},
                    "project": {"type": "string", "description": "Project name (substring)"},
                    "parent_task_id": {
                        "type": "string",
                        "description": (
                            "Nest under this task or project ID (task `id` / project `id`); "
                            "cannot be combined with project"
                        ),
                    },
                    "due": {"type": "string", "description": _DUE_INPUT},
                    "defer": {"type": "string", "description": _DEFER_INPUT},
                    "flagged": {"type": "boolean"},
                    "note": {"type": "string"},
                    "repeat_every": {
                        "type": "string",
                        "description": "Recurrence interval, e.g. '30d', '6w', '3m', '1y'",
                    },
                    "repeat_from": {
                        "type": "string",
                        "enum": [
                            "fixed",
                            "completion",
                            "start-after-completion",
                            "due-after-completion",
                        ],
                        "description": "Recurrence anchor (default fixed calendar schedule)",
                    },
                    "repetition_rule": {
                        "type": "string",
                        "description": "Raw OmniFocus RRULE, overrides repeat_every",
                    },
                    "repetition_method": {
                        "type": "string",
                        "description": "Raw OmniFocus repetition-method override",
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="complete_task",
            description="Mark a task as completed by ID or fuzzy name.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Task ID or name fragment"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="update_task",
            description="Update a task's fields or mark it dropped.",
            inputSchema={
                "type": "object",
                "properties": {
                    "timezone": _TIMEZONE_INPUT,
                    "task_id": {"type": "string", "description": _TASK_ID},
                    "name": {"type": "string"},
                    "project_id": {
                        "type": "string",
                        "description": "Move task into this project. " + _PROJECT_ID,
                    },
                    "clear_project": {
                        "type": "boolean",
                        "description": "Remove project assignment and move task to inbox",
                    },
                    "inbox": {
                        "type": "boolean",
                        "description": "When true, move task to inbox",
                    },
                    "due": {"type": "string", "description": _DUE_UPDATE},
                    "defer": {"type": "string", "description": _DEFER_UPDATE},
                    "flagged": {"type": "boolean"},
                    "note": {"type": "string"},
                    "estimate": {
                        "type": ["integer", "string"],
                        "description": "Estimated minutes or empty to clear",
                    },
                    "tag_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Replace tag IDs on the task (tag `id` values, not names)",
                    },
                    "clear_tags": {"type": "boolean"},
                    "dropped": {"type": "boolean"},
                    "repeat_every": {
                        "type": "string",
                        "description": "Recurrence interval, e.g. '30d', '6w', '3m', '1y'",
                    },
                    "repeat_from": {
                        "type": "string",
                        "enum": [
                            "fixed",
                            "completion",
                            "start-after-completion",
                            "due-after-completion",
                        ],
                        "description": "Recurrence anchor (default fixed calendar schedule)",
                    },
                    "repetition_rule": {
                        "type": "string",
                        "description": "Raw OmniFocus RRULE, overrides repeat_every",
                    },
                    "repetition_method": {
                        "type": "string",
                        "description": "Raw OmniFocus repetition-method override",
                    },
                },
                "required": ["task_id"],
            },
        ),
        Tool(
            name="get_project",
            description="Get a single project by its OmniFocus ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": _PROJECT_ID},
                },
                "required": ["project_id"],
            },
        ),
        Tool(
            name="add_project",
            description="Create a new OmniFocus project.",
            inputSchema={
                "type": "object",
                "properties": {
                    "timezone": _TIMEZONE_INPUT,
                    "name": {"type": "string"},
                    "folder": {"type": "string", "description": "Folder name substring"},
                    "due": {"type": "string", "description": _DUE_INPUT},
                    "defer": {"type": "string", "description": _DEFER_INPUT},
                    "flagged": {"type": "boolean"},
                    "note": {"type": "string"},
                    "status": {"type": "string", "enum": ["active", "inactive"]},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="update_project",
            description="Update a project's fields, status, or folder assignment.",
            inputSchema={
                "type": "object",
                "properties": {
                    "timezone": _TIMEZONE_INPUT,
                    "project_id": {"type": "string", "description": _PROJECT_ID},
                    "name": {"type": "string"},
                    "folder_id": {
                        "type": "string",
                        "description": "Move project into this folder. " + _FOLDER_ID,
                    },
                    "clear_folder": {
                        "type": "boolean",
                        "description": "Remove folder assignment from the project",
                    },
                    "due": {"type": "string", "description": _DUE_UPDATE},
                    "defer": {"type": "string", "description": _DEFER_UPDATE},
                    "flagged": {"type": "boolean"},
                    "note": {"type": "string"},
                    "status": {"type": "string", "enum": ["active", "inactive", "done", "dropped"]},
                    "tag_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Replace tag IDs on the project (tag `id` values)",
                    },
                    "clear_tags": {"type": "boolean"},
                },
                "required": ["project_id"],
            },
        ),
        Tool(
            name="complete_project",
            description="Mark a project as completed by ID or fuzzy name.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Project ID or name fragment"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="list_projects",
            description="List OmniFocus projects.",
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["active", "all", "inactive", "done", "dropped"],
                        "description": "Filter by status (default: active)",
                    },
                    "tag": {"type": "string", "description": "Tag name substring"},
                    "tag_id": {"type": "string", "description": "Exact " + _TAG_ID},
                },
            },
        ),
        Tool(
            name="list_projects_for_review",
            description="List active and inactive projects that are due for review.",
            inputSchema={
                "type": "object",
                "properties": {
                    "due_only": {
                        "type": "boolean",
                        "description": "When false, include non-due projects as well",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max projects to return (default 50)",
                    },
                },
            },
        ),
        Tool(
            name="mark_project_reviewed",
            description="Stamp a project as reviewed and recalculate next review when possible.",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": _PROJECT_ID},
                    "reviewed_at": {
                        "type": "string",
                        "description": (
                            "Optional ISO 8601 instant, e.g. 2026-03-22T15:40:11Z; "
                            "without an offset it is read as UTC. Defaults to now."
                        ),
                    },
                },
                "required": ["project_id"],
            },
        ),
        Tool(
            name="list_folders",
            description="List all OmniFocus folders.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_folder",
            description="Get a single folder by its OmniFocus ID.",
            inputSchema={
                "type": "object",
                "properties": {"folder_id": {"type": "string", "description": _FOLDER_ID}},
                "required": ["folder_id"],
            },
        ),
        Tool(
            name="get_folder_tree",
            description="Return the nested folder hierarchy with direct child projects.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="add_folder",
            description="Create a new OmniFocus folder.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "parent_folder_id": {"type": "string", "description": "Parent " + _FOLDER_ID},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="update_folder",
            description="Rename or move a folder under another folder.",
            inputSchema={
                "type": "object",
                "properties": {
                    "folder_id": {"type": "string", "description": _FOLDER_ID},
                    "name": {"type": "string"},
                    "parent_folder_id": {
                        "type": "string",
                        "description": "New parent " + _FOLDER_ID,
                    },
                    "clear_parent": {"type": "boolean"},
                },
                "required": ["folder_id"],
            },
        ),
        Tool(
            name="drop_folder",
            description="Drop a folder by ID.",
            inputSchema={
                "type": "object",
                "properties": {"folder_id": {"type": "string", "description": _FOLDER_ID}},
                "required": ["folder_id"],
            },
        ),
        Tool(
            name="list_tags",
            description="List OmniFocus tags/contexts.",
            inputSchema={
                "type": "object",
                "properties": {
                    "all": {
                        "type": "boolean",
                        "description": "Include dropped/hidden tags",
                    }
                },
            },
        ),
        Tool(
            name="get_tag",
            description="Get a single tag by its OmniFocus ID.",
            inputSchema={
                "type": "object",
                "properties": {"tag_id": {"type": "string", "description": _TAG_ID}},
                "required": ["tag_id"],
            },
        ),
        Tool(
            name="add_tag",
            description="Create a new OmniFocus tag.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "parent_tag_id": {"type": "string", "description": "Parent " + _TAG_ID},
                    "note": {"type": "string"},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="update_tag",
            description="Rename or move a tag under another tag.",
            inputSchema={
                "type": "object",
                "properties": {
                    "tag_id": {"type": "string", "description": _TAG_ID},
                    "name": {"type": "string"},
                    "parent_tag_id": {"type": "string", "description": "New parent " + _TAG_ID},
                    "clear_parent": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["tag_id"],
            },
        ),
        Tool(
            name="drop_tag",
            description="Drop a tag by ID.",
            inputSchema={
                "type": "object",
                "properties": {"tag_id": {"type": "string", "description": _TAG_ID}},
                "required": ["tag_id"],
            },
        ),
        Tool(
            name="sync_now",
            description="Trigger a full sync from the WebDAV server.",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def _structured_result(name: str, contents: list[TextContent]) -> CallToolResult:
    """Attach ``structuredContent`` to a handler's JSON text result.

    The text content is returned unchanged for backward compatibility. Error payloads
    (``{"error": ...}``) are flagged with ``isError`` and carry no structured content; top-level
    arrays are wrapped in an object (``LIST_RESULT_KEYS``) because MCP requires structured content
    to be an object.
    """
    data = json.loads(contents[0].text)
    if isinstance(data, dict) and set(data) == {"error"}:
        return CallToolResult(content=list(contents), isError=True)
    if isinstance(data, list):
        data = {LIST_RESULT_KEYS[name]: data}
    return CallToolResult(content=list(contents), structuredContent=data)


@server.call_tool()  # type: ignore[untyped-decorator]
async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Dispatch a tool call and return text plus schema-conforming structured content."""
    return _structured_result(name, await _dispatch(name, arguments))


async def _dispatch(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Dispatch incoming tool calls to the appropriate handler."""
    handlers: dict[str, Any] = {
        "list_tasks": _handle_list_tasks,
        "search_tasks": _handle_search_tasks,
        "get_task": _handle_get_task,
        "add_task": _handle_add_task,
        "complete_task": _handle_complete_task,
        "update_task": _handle_update_task,
        "get_project": _handle_get_project,
        "add_project": _handle_add_project,
        "update_project": _handle_update_project,
        "complete_project": _handle_complete_project,
        "list_projects": _handle_list_projects,
        "list_projects_for_review": _handle_list_projects_for_review,
        "mark_project_reviewed": _handle_mark_project_reviewed,
        "list_folders": _handle_list_folders,
        "get_folder": _handle_get_folder,
        "get_folder_tree": _handle_get_folder_tree,
        "add_folder": _handle_add_folder,
        "update_folder": _handle_update_folder,
        "drop_folder": _handle_drop_folder,
        "list_tags": _handle_list_tags,
        "get_tag": _handle_get_tag,
        "add_tag": _handle_add_tag,
        "update_tag": _handle_update_tag,
        "drop_tag": _handle_drop_tag,
        "sync_now": _handle_sync_now,
    }
    handler = handlers.get(name)
    if handler is None:
        return _text({"error": f"Unknown tool: {name}"})
    try:
        typed_handler = cast(Callable[[dict[str, Any]], Awaitable[list[TextContent]]], handler)
        with local_timezone(arguments.get("timezone")):
            return await typed_handler(arguments)
    except OFError as exc:
        return _text({"error": str(exc)})


async def _handle_list_tasks(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().list_tasks(
            inbox=bool(args.get("inbox")),
            today=bool(args.get("today")),
            flagged=bool(args.get("flagged")),
            due=bool(args.get("due")),
            no_due=bool(args.get("no_due")),
            no_defer=bool(args.get("no_defer")),
            available=bool(args.get("available")),
            overdue=bool(args.get("overdue")),
            has_project=bool(args.get("has_project")),
            project=str(args["project"]) if "project" in args else None,
            project_status=str(args.get("project_status", "all")),
            tag=str(args["tag"]) if "tag" in args else None,
            tag_id=str(args["tag_id"]) if "tag_id" in args else None,
            limit=int(args.get("limit", 50)),
        )
    )


async def _handle_search_tasks(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().search_tasks(
            query=str(args.get("query", "")),
            limit=int(args.get("limit", 10)),
        )
    )


async def _handle_get_task(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().get_task(task_id=str(args.get("task_id", ""))))


async def _handle_add_task(args: dict[str, Any]) -> list[TextContent]:
    model = await _load_model()
    project_id: str | None = None
    if args.get("project"):
        needle = str(args["project"]).lower()
        matches = [
            project
            for project in model.projects.values()
            if needle in project.name.lower() and project.status not in {"done", "dropped"}
        ]
        if not matches:
            return _text({"error": f"No project matching {args['project']!r}"})
        project_id = matches[0].id
    return await _service_text(
        _service().add_task(
            name=str(args.get("name", "")),
            project_id=project_id,
            parent_task_id=str(args["parent_task_id"]) if "parent_task_id" in args else None,
            validation_model=model,
            due=str(args["due"]) if "due" in args else None,
            defer=str(args["defer"]) if "defer" in args else None,
            flagged=bool(args.get("flagged", False)),
            note=str(args.get("note", "")),
            repeat_every=str(args["repeat_every"]) if "repeat_every" in args else None,
            repeat_from=str(args["repeat_from"]) if "repeat_from" in args else None,
            repetition_rule=str(args["repetition_rule"]) if "repetition_rule" in args else None,
            repetition_method=(
                str(args["repetition_method"]) if "repetition_method" in args else None
            ),
        )
    )


async def _handle_complete_task(args: dict[str, Any]) -> list[TextContent]:
    query = str(args.get("query", ""))
    model = await _load_model()
    results = find_tasks(query, model.active_tasks, limit=5)
    if not results:
        return _text({"error": f"No active task matching {query!r}"})
    task = results[0].task

    async with OFocusStore.from_env() as store:
        result = await store.complete_task(task)

    return _text(result)


async def _handle_update_task(args: dict[str, Any]) -> list[TextContent]:
    tag_ids = tuple(str(tag_id) for tag_id in args["tag_ids"]) if "tag_ids" in args else None
    return await _service_text(
        _service().update_task(
            task_id=str(args.get("task_id", "")),
            name=str(args["name"]) if "name" in args else None,
            project_id=str(args["project_id"]) if "project_id" in args else None,
            clear_project=bool(args.get("clear_project", False)),
            inbox=bool(args["inbox"]) if "inbox" in args else None,
            due=str(args["due"]) if "due" in args else None,
            defer=str(args["defer"]) if "defer" in args else None,
            flagged=bool(args["flagged"]) if "flagged" in args else None,
            note=str(args["note"]) if "note" in args else None,
            estimate=cast(int | str | None, args["estimate"]) if "estimate" in args else None,
            tag_ids=tag_ids,
            clear_tags=bool(args.get("clear_tags", False)),
            dropped=bool(args["dropped"]) if "dropped" in args else None,
            repeat_every=str(args["repeat_every"]) if "repeat_every" in args else None,
            repeat_from=str(args["repeat_from"]) if "repeat_from" in args else None,
            repetition_rule=str(args["repetition_rule"]) if "repetition_rule" in args else None,
            repetition_method=(
                str(args["repetition_method"]) if "repetition_method" in args else None
            ),
        )
    )


async def _handle_add_project(args: dict[str, Any]) -> list[TextContent]:
    model = await _load_model()
    folder_id: str | None = None
    if args.get("folder"):
        needle = str(args["folder"]).lower()
        matches = [folder for folder in model.folders.values() if needle in folder.name.lower()]
        if not matches:
            return _text({"error": f"No folder matching {args['folder']!r}"})
        if len(matches) > 1:
            return _text({"error": f"Multiple folders match {args['folder']!r}"})
        folder_id = matches[0].id
    return await _service_text(
        _service().add_project(
            name=str(args.get("name", "")),
            folder_id=folder_id,
            validation_model=model,
            due=str(args["due"]) if "due" in args else None,
            defer=str(args["defer"]) if "defer" in args else None,
            flagged=bool(args.get("flagged", False)),
            note=str(args.get("note", "")),
            status=str(args.get("status", "active")),
        )
    )


async def _handle_get_project(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().get_project(project_id=str(args.get("project_id", ""))))


async def _handle_update_project(args: dict[str, Any]) -> list[TextContent]:
    tag_ids = tuple(str(tag_id) for tag_id in args["tag_ids"]) if "tag_ids" in args else None
    return await _service_text(
        _service().update_project(
            project_id=str(args.get("project_id", "")),
            name=str(args["name"]) if "name" in args else None,
            folder_id=str(args["folder_id"]) if "folder_id" in args else None,
            clear_folder=bool(args.get("clear_folder", False)),
            due=str(args["due"]) if "due" in args else None,
            defer=str(args["defer"]) if "defer" in args else None,
            flagged=bool(args["flagged"]) if "flagged" in args else None,
            note=str(args["note"]) if "note" in args else None,
            status=str(args["status"]) if "status" in args else None,
            tag_ids=tag_ids,
            clear_tags=bool(args.get("clear_tags", False)),
        )
    )


async def _handle_complete_project(args: dict[str, Any]) -> list[TextContent]:
    query = str(args.get("query", ""))
    model = await _load_model()
    project = model.projects.get(query)
    if project is None:
        needle = query.lower()
        matches = [
            candidate for candidate in model.projects.values() if needle in candidate.name.lower()
        ]
        if not matches:
            return _text({"error": f"No project matching {query!r}"})
        if len(matches) > 1:
            return _text({"error": f"Multiple projects match {query!r}"})
        project = matches[0]

    return await _service_text(_service().complete_project(project_id=project.id))


async def _handle_list_projects(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().list_projects(
            status=str(args.get("status", "active")),
            tag=str(args["tag"]) if "tag" in args else None,
            tag_id=str(args["tag_id"]) if "tag_id" in args else None,
        )
    )


async def _handle_list_projects_for_review(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().list_projects_for_review(
            due_only=bool(args.get("due_only", True)),
            limit=int(args.get("limit", 50)),
        )
    )


async def _handle_mark_project_reviewed(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().mark_project_reviewed(
            project_id=str(args.get("project_id", "")),
            reviewed_at=str(args["reviewed_at"]) if "reviewed_at" in args else None,
        )
    )


async def _handle_list_folders(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().list_folders())


async def _handle_get_folder(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().get_folder(folder_id=str(args.get("folder_id", ""))))


async def _handle_get_folder_tree(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().get_folder_tree())


async def _handle_add_folder(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().add_folder(
            name=str(args.get("name", "")),
            parent_folder_id=str(args["parent_folder_id"]) if "parent_folder_id" in args else None,
        )
    )


async def _handle_update_folder(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().update_folder(
            folder_id=str(args.get("folder_id", "")),
            name=str(args["name"]) if "name" in args else None,
            parent_folder_id=str(args["parent_folder_id"]) if "parent_folder_id" in args else None,
            clear_parent=bool(args.get("clear_parent", False)),
        )
    )


async def _handle_drop_folder(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().drop_folder(folder_id=str(args.get("folder_id", ""))))


async def _handle_list_tags(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().list_tags(include_hidden=bool(args.get("all", False))))


async def _handle_get_tag(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().get_tag(tag_id=str(args.get("tag_id", ""))))


async def _handle_add_tag(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().add_tag(
            name=str(args.get("name", "")),
            parent_tag_id=str(args["parent_tag_id"]) if "parent_tag_id" in args else None,
            note=str(args.get("note", "")),
        )
    )


async def _handle_update_tag(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(
        _service().update_tag(
            tag_id=str(args.get("tag_id", "")),
            name=str(args["name"]) if "name" in args else None,
            parent_tag_id=str(args["parent_tag_id"]) if "parent_tag_id" in args else None,
            clear_parent=bool(args.get("clear_parent", False)),
            note=str(args["note"]) if "note" in args else None,
        )
    )


async def _handle_drop_tag(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().drop_tag(tag_id=str(args.get("tag_id", ""))))


async def _handle_sync_now(args: dict[str, Any]) -> list[TextContent]:
    return await _service_text(_service().sync_now())


def _task_summary(task: Any, model: OFModel) -> dict[str, Any]:
    """Return a concise dict representation of a task."""
    return task_summary(task, model)


def _project_summary(project: Any, model: OFModel, *, now: Any = None) -> dict[str, Any]:
    """Return a concise dict representation of a project."""
    return project_summary(project, model, now=now)


def _project_review_sort_key(summary: dict[str, Any], review_state: Any) -> tuple[Any, ...]:
    """Return a stable sort key for review queues."""
    return project_review_sort_key(summary, review_state)


def _folder_summary(folder: Any, model: OFModel) -> dict[str, Any]:
    """Return a concise dict representation of a folder."""
    return folder_summary(folder, model)


def _tag_summary(tag: Any, model: OFModel) -> dict[str, Any]:
    """Return a concise dict representation of a tag."""
    return tag_summary(tag, model)


def _parse_optional_date(value: str | None) -> Any:
    """Parse an optional ISO 8601 date/datetime string."""
    return parse_optional_date(value)


def _parse_optional_utc_datetime(value: str | None) -> Any:
    """Parse an optional ISO 8601 UTC timestamp string."""
    return parse_optional_utc_datetime(value)


def _validate_folder_parent_change(
    *,
    model: OFModel,
    folder_id: str,
    parent_folder_id: str | None,
    clear_parent: bool,
) -> str | None:
    """Validate requested folder reparenting."""
    return validate_folder_parent_change(
        model=model,
        folder_id=folder_id,
        parent_folder_id=parent_folder_id,
        clear_parent=clear_parent,
    )


def _validate_tag_parent_change(
    *,
    model: OFModel,
    tag_id: str,
    parent_tag_id: str | None,
    clear_parent: bool,
) -> str | None:
    """Validate requested tag reparenting."""
    return validate_tag_parent_change(
        model=model,
        tag_id=tag_id,
        parent_tag_id=parent_tag_id,
        clear_parent=clear_parent,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Start the MCP server over stdio.

    This is the entry point registered as ``of-mcp`` in ``pyproject.toml``.
    """

    async def _serve() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )

    asyncio.run(_serve())


if __name__ == "__main__":  # pragma: no cover
    main()
