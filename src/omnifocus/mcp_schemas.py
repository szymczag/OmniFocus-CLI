"""JSON Schemas describing the structured output of every MCP tool.

MCP clients (and agents that write code against tools, e.g. "code mode") use ``outputSchema`` to
know result field names without guessing. Every schema here is ``type: object`` as the MCP spec
requires; tools whose JSON text is a top-level array expose it in ``structuredContent`` wrapped in
an object (see :data:`LIST_RESULT_KEYS`). Objects allow additional properties so new fields can be
added without breaking clients.
"""

from __future__ import annotations

__author__ = "Maciej Szymczak <maciej@szymczak.at>"

from typing import Any

_STR: dict[str, Any] = {"type": "string"}
_NSTR: dict[str, Any] = {"type": ["string", "null"]}
_BOOL: dict[str, Any] = {"type": "boolean"}
_INT: dict[str, Any] = {"type": "integer"}
_NINT: dict[str, Any] = {"type": ["integer", "null"]}
_STR_LIST: dict[str, Any] = {"type": "array", "items": _STR}
# Timestamps are UTC instants; due and defer dates are floating local times.
_UTC = "UTC instant, ISO 8601 with offset (e.g. 2026-03-22T15:40:11+00:00)"
_LOCAL = (
    "local wall-clock time without offset, YYYY-MM-DDTHH:MM:SS, as shown in the "
    "OmniFocus app on every device (not UTC)"
)


def _d(base: dict[str, Any], description: str) -> dict[str, Any]:
    return {**base, "description": description}


def _obj(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required if required is not None else list(properties),
    }


# ---------------------------------------------------------------------------
# Entity shapes
# ---------------------------------------------------------------------------

TASK_SUMMARY: dict[str, Any] = _obj(
    {
        "id": _d(_STR, "Task ID; pass as task_id to get_task/update_task/complete_task"),
        "name": _STR,
        "project": _d(_NSTR, "Containing project name, null for inbox tasks"),
        "project_id": _d(_NSTR, "Containing project ID"),
        "project_status": _d(_NSTR, "active, inactive, done or dropped"),
        "project_folder_name": _NSTR,
        "inbox": _BOOL,
        "flagged": _BOOL,
        "due": _d(_NSTR, f"Due date, {_LOCAL}"),
        "start": _d(_NSTR, f"Defer date (OmniFocus internal name), {_LOCAL}"),
        "defer": _d(_NSTR, f"Defer date (alias of start), {_LOCAL}"),
        "completed": _d(_NSTR, f"Completion time, {_UTC}"),
        "note": _STR,
        "tag_ids": _STR_LIST,
        "tag_names": _STR_LIST,
    }
)

SEARCH_RESULT: dict[str, Any] = {
    **TASK_SUMMARY,
    "properties": {
        "score": {"type": "number", "description": "Fuzzy match score"},
        **TASK_SUMMARY["properties"],
    },
    "required": ["score", *TASK_SUMMARY["required"]],
}

_PROJECT_FIELDS: dict[str, Any] = {
    "id": _d(_STR, "Project ID; pass as project_id to get_project/update_project"),
    "name": _STR,
    "folder_id": _NSTR,
    "status": _d(_STR, "active, inactive, done or dropped"),
    "singleton": _d(_BOOL, "True for single-action lists"),
    "rank": _INT,
    "added": _d(_STR, _UTC),
    "modified": _d(_STR, _UTC),
    "flagged": _BOOL,
    "due": _d(_NSTR, f"Due date, {_LOCAL}"),
    "start": _d(_NSTR, f"Defer date, {_LOCAL}"),
    "note": _STR,
    "completed": _d(_NSTR, f"Completion time, {_UTC}"),
    "last_review": _d(_NSTR, _UTC),
    "next_review": _d(_NSTR, _UTC),
    "review_interval": _NSTR,
    "tag_ids": _STR_LIST,
    "repetition_rule": _NSTR,
    "repetition_method": _NSTR,
    "repetition_schedule_type": _NSTR,
    "repetition_anchor_date": _NSTR,
    "catch_up_automatically": _BOOL,
    "next_clone_identifier": _INT,
    "due_date_alarm_policy": _NSTR,
    "defer_date_alarm_policy": _NSTR,
    "latest_time_to_start_alarm_policy": _NSTR,
    "planned_date_alarm_policy": _NSTR,
}
_PROJECT_REQUIRED = ["id", "name", "folder_id", "status", "flagged", "due", "start", "tag_ids"]

PROJECT: dict[str, Any] = _obj(_PROJECT_FIELDS, required=_PROJECT_REQUIRED)

PROJECT_SUMMARY: dict[str, Any] = _obj(
    {
        **_PROJECT_FIELDS,
        "folder_name": _NSTR,
        "tag_names": _STR_LIST,
        "review_due": _d(_BOOL, "Whether the project currently needs review"),
        "review_basis": _d(_STR, "next_review, interval or unknown"),
    },
    required=[*_PROJECT_REQUIRED, "folder_name", "tag_names", "review_due", "review_basis"],
)

MARK_REVIEWED_RESULT: dict[str, Any] = {
    **PROJECT_SUMMARY,
    "properties": {
        **PROJECT_SUMMARY["properties"],
        "status": _d(_STR, "Always 'reviewed' (replaces the project status field)"),
        "next_review_recalculated": _BOOL,
    },
    "required": [*PROJECT_SUMMARY["required"], "next_review_recalculated"],
}

FOLDER: dict[str, Any] = _obj(
    {
        "id": _d(_STR, "Folder ID; pass as folder_id to get_folder/update_folder"),
        "name": _STR,
        "parent_folder_id": _NSTR,
        "rank": _INT,
        "added": _d(_STR, _UTC),
        "modified": _d(_STR, _UTC),
    }
)

FOLDER_SUMMARY: dict[str, Any] = _obj(
    {
        **FOLDER["properties"],
        "child_folder_ids": _STR_LIST,
        "project_ids": _STR_LIST,
    }
)

TAG_SUMMARY: dict[str, Any] = _obj(
    {
        "id": _d(_STR, "Tag ID; pass as tag_id / in tag_ids to other tools"),
        "name": _STR,
        "parent_tag_id": _NSTR,
        "rank": _INT,
        "added": _d(_NSTR, _UTC),
        "modified": _d(_NSTR, _UTC),
        "note": _STR,
        "hidden": _d(_NSTR, f"When dropped/hidden, {_UTC}; null if visible"),
        "parent_name": _NSTR,
        "child_tag_ids": _STR_LIST,
    }
)

FOLDER_TREE: dict[str, Any] = {
    "type": "object",
    "$defs": {
        "project": PROJECT,
        "node": {
            "type": "object",
            "properties": {
                "folder": FOLDER,
                "children": {"type": "array", "items": {"$ref": "#/$defs/node"}},
                "projects": {"type": "array", "items": {"$ref": "#/$defs/project"}},
            },
            "required": ["folder", "children", "projects"],
        },
    },
    "properties": {
        "folders": {"type": "array", "items": {"$ref": "#/$defs/node"}},
        "no_folder_projects": {"type": "array", "items": {"$ref": "#/$defs/project"}},
        "dangling_folder_projects": {"type": "array", "items": {"$ref": "#/$defs/project"}},
    },
    "required": ["folders", "no_folder_projects", "dangling_folder_projects"],
}


def _mutation(id_field: str, kind: str, statuses: list[str]) -> dict[str, Any]:
    return _obj(
        {
            "status": {"type": "string", "enum": statuses},
            id_field: _d(_STR, f"ID of the affected {kind}"),
            "name": _STR,
        }
    )


SYNC_RESULT: dict[str, Any] = _obj(
    {
        "status": {"type": "string", "enum": ["synced"]},
        "tasks": _d(_INT, "Number of tasks in the database"),
        "projects": _INT,
        "folders": _INT,
        "tags": _INT,
    }
)


def _list(key: str, item: dict[str, Any]) -> dict[str, Any]:
    return _obj({key: {"type": "array", "items": item}})


# ---------------------------------------------------------------------------
# Per-tool mapping
# ---------------------------------------------------------------------------

#: Tools whose JSON text is a top-level array; structuredContent wraps it under this key.
LIST_RESULT_KEYS: dict[str, str] = {
    "list_tasks": "tasks",
    "search_tasks": "tasks",
    "list_projects": "projects",
    "list_projects_for_review": "projects",
    "list_folders": "folders",
    "list_tags": "tags",
}

OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "list_tasks": _list("tasks", TASK_SUMMARY),
    "search_tasks": _list("tasks", SEARCH_RESULT),
    "get_task": TASK_SUMMARY,
    "add_task": _mutation("task_id", "task", ["created"]),
    "complete_task": _mutation("task_id", "task", ["completed"]),
    "update_task": _mutation("task_id", "task", ["updated", "dropped"]),
    "get_project": PROJECT_SUMMARY,
    "add_project": _mutation("project_id", "project", ["created"]),
    "update_project": _mutation("project_id", "project", ["updated", "completed", "dropped"]),
    "complete_project": _mutation("project_id", "project", ["completed"]),
    "list_projects": _list("projects", PROJECT_SUMMARY),
    "list_projects_for_review": _list("projects", PROJECT_SUMMARY),
    "mark_project_reviewed": MARK_REVIEWED_RESULT,
    "list_folders": _list("folders", FOLDER_SUMMARY),
    "get_folder": FOLDER_SUMMARY,
    "get_folder_tree": FOLDER_TREE,
    "add_folder": _mutation("folder_id", "folder", ["created"]),
    "update_folder": _mutation("folder_id", "folder", ["updated"]),
    "drop_folder": _mutation("folder_id", "folder", ["dropped"]),
    "list_tags": _list("tags", TAG_SUMMARY),
    "get_tag": TAG_SUMMARY,
    "add_tag": _mutation("tag_id", "tag", ["created"]),
    "update_tag": _mutation("tag_id", "tag", ["updated"]),
    "drop_tag": _mutation("tag_id", "tag", ["dropped"]),
    "sync_now": SYNC_RESULT,
}
