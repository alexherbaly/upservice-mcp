#!/usr/bin/env python3
"""
MCP Server for the Upservice Public API (https://public.upservice.io).

Upservice is a project/task management and CRM platform. This server wraps the
public REST API (OpenAPI spec at https://public.upservice.io/openapi.json) and
exposes tools for working with employees, projects, sprints, tasks, tags,
directories/directory records, contacts, sales pipelines, and channel messages.

Authentication:
    Upservice uses a simple API-key scheme. The key is sent as the raw value of
    the `Authorization` header (NOT prefixed with "Bearer "), e.g.:

        Authorization: UPS-XXXX-XXXX-XXXX-XXXX

    Set the key via the UPSERVICE_API_KEY environment variable. You can obtain
    a personal API key from your Upservice account settings.

Multiple workspaces:
    Each Upservice workspace has its own API key. Configure one env var per
    workspace as UPSERVICE_API_KEY_<NAME> (e.g. UPSERVICE_API_KEY_ACME); every
    tool then accepts an optional `workspace` argument ("acme"). The workspace
    used when it's omitted is UPSERVICE_DEFAULT_WORKSPACE, else the plain
    UPSERVICE_API_KEY one (named "default"), else the only configured one.

Notes on coverage:
    This server aims for broad coverage of the documented endpoints. For
    request bodies with many optional/advanced fields, each tool exposes the
    core, commonly-used fields explicitly (validated via Pydantic) plus an
    optional `extra_fields` dict that is merged into the JSON body verbatim,
    so advanced/uncommon fields documented in the Upservice API can still be
    supplied without waiting for this server to be updated.

Notes on error handling:
    Each tool's own `except Exception as e: return _handle_api_error(e)` only
    covers errors raised while the tool body runs (HTTP/API failures). Invalid
    *arguments* (wrong type, extra field, a string shorter than min_length,
    etc.) are rejected by FastMCP's Pydantic-based argument validation before
    the tool body starts, so they surface as an MCP-level tool error rather
    than the `_handle_api_error()`-formatted "Error: ..." string. Both are
    valid, clearly-labeled error responses to the calling client -- just via
    two different channels depending on whether the problem is in the request
    shape or in what the API did with a well-formed request.
"""

import asyncio
import contextvars
import functools
import json
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union

import httpx
from pydantic import BaseModel, ConfigDict, Field
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

API_BASE_URL = os.environ.get("UPSERVICE_API_BASE_URL", "https://public.upservice.io").rstrip("/")
MAX_RETRIES = 3
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

LEGACY_KEY_ENV = "UPSERVICE_API_KEY"
WORKSPACE_KEY_PREFIX = "UPSERVICE_API_KEY_"
DEFAULT_WORKSPACE_ENV = "UPSERVICE_DEFAULT_WORKSPACE"
LEGACY_WORKSPACE_NAME = "default"


def _load_workspaces(env: Dict[str, str]) -> Dict[str, str]:
    """Collect workspace name -> API key from the environment.

    Each Upservice workspace needs its own API key, so every workspace is configured as
    UPSERVICE_API_KEY_<NAME> (the name is the lowercased suffix, e.g. UPSERVICE_API_KEY_ACME
    -> "acme"). A plain UPSERVICE_API_KEY is still honored and becomes the "default"
    workspace, so single-key setups keep working unchanged.
    """
    workspaces: Dict[str, str] = {}
    legacy = env.get(LEGACY_KEY_ENV, "").strip()
    if legacy:
        workspaces[LEGACY_WORKSPACE_NAME] = legacy
    for var, value in env.items():
        if var.startswith(WORKSPACE_KEY_PREFIX) and value.strip():
            name = var[len(WORKSPACE_KEY_PREFIX):].strip().lower()
            if name:
                workspaces[name] = value.strip()
    return dict(sorted(workspaces.items()))


def _pick_default_workspace(workspaces: Dict[str, str], env: Dict[str, str]) -> Optional[str]:
    """The workspace used when a tool call doesn't name one.

    UPSERVICE_DEFAULT_WORKSPACE wins; otherwise the legacy UPSERVICE_API_KEY workspace;
    otherwise the only configured workspace. With several workspaces and no explicit
    default there is none, so every call must name its workspace instead of silently
    writing into whichever one happens to sort first.
    """
    explicit = env.get(DEFAULT_WORKSPACE_ENV, "").strip().lower()
    if explicit:
        return explicit
    if LEGACY_WORKSPACE_NAME in workspaces:
        return LEGACY_WORKSPACE_NAME
    if len(workspaces) == 1:
        return next(iter(workspaces))
    return None


WORKSPACES = _load_workspaces(dict(os.environ))
DEFAULT_WORKSPACE = _pick_default_workspace(WORKSPACES, dict(os.environ))

# Set per tool call by _tool() from the call's `workspace` argument; read by _resolve_api_key().
_active_workspace: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("upservice_workspace", default=None)


def _resolve_api_key() -> Tuple[str, str]:
    """Return (workspace_name, api_key) for the current tool call, or raise a RuntimeError
    whose message tells the caller exactly what to pass or configure."""
    if not WORKSPACES:
        raise RuntimeError(
            "No Upservice API key configured. Set UPSERVICE_API_KEY (single workspace) or "
            "UPSERVICE_API_KEY_<NAME> for each workspace (e.g. UPSERVICE_API_KEY_ACME) in the "
            "MCP server's env, then restart the MCP client."
        )
    available = ", ".join(WORKSPACES)
    requested = _active_workspace.get()
    name = requested.strip().lower() if requested and requested.strip() else DEFAULT_WORKSPACE
    if name is None:
        raise RuntimeError(
            f"Several Upservice workspaces are configured ({available}) and no default is set, "
            f"so pass `workspace` with one of them (or set {DEFAULT_WORKSPACE_ENV})."
        )
    if name not in WORKSPACES:
        source = "Requested" if requested else f"Default ({DEFAULT_WORKSPACE_ENV})"
        raise RuntimeError(f"{source} workspace '{name}' is not configured. Available: {available}.")
    return name, WORKSPACES[name]


def _workspace_field_description() -> str:
    names = ", ".join(WORKSPACES) or "none configured"
    default = f"default: {DEFAULT_WORKSPACE}" if DEFAULT_WORKSPACE else "no default, so it is required"
    return (
        f"Upservice workspace to run this call against ({default}). Configured workspaces: {names}. "
        "IDs (employees, projects, tasks, ...) belong to one workspace, so keep using the same "
        "workspace for follow-up calls on the same objects. See upservice_list_workspaces."
    )


mcp = FastMCP("upservice_mcp")


class ToolInput(BaseModel):
    """Base for every tool's input model: adds the per-call `workspace` selector.

    exclude=True keeps it out of model_dump(), so it never leaks into query params or
    request bodies that tools build from model_dump()."""

    workspace: Optional[str] = Field(default=None, description=_workspace_field_description(), exclude=True)


def _tool(**kwargs: Any):
    """Drop-in for @mcp.tool(...) that makes the call's `workspace` argument visible to
    _request()/_upload_file() via a context variable, so individual tools don't have to
    thread it through by hand."""
    register = mcp.tool(**kwargs)

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(params):
            token = _active_workspace.set(params.workspace)
            try:
                return await fn(params)
            finally:
                _active_workspace.reset(token)

        return register(wrapper)

    return decorator


# ---------------------------------------------------------------------------
# Shared enums (mirrors the Upservice OpenAPI schema)
# ---------------------------------------------------------------------------

class TaskKind(str, Enum):
    TASK = "task"
    MEETING = "meeting"
    AGREEMENT = "agreement"
    ACQUAINTANCE = "acquaintance"
    AGREEMENT_TASK = "agreement_task"
    TICKET = "ticket"


class TaskStatus(str, Enum):
    TODO = "todo"
    NOTASSIGNED = "notassigned"
    BACKLOG = "backlog"
    PROGRESS = "progress"
    REVIEW = "review"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    DELETED = "deleted"
    PENDING = "pending"
    OUTDATED = "outdated"
    AI = "ai"
    ONHOLD = "onhold"


class AgreementAction(str, Enum):
    PROGRESS = "progress"
    APPROVED = "approved"
    REJECTED = "rejected"


class TagType(str, Enum):
    TEXT = "text"
    NUMBER = "number"
    ADDRESS = "address"
    DATE = "date"
    RICHARD = "richard"


class TagEntityType(str, Enum):
    TASK = "task"
    CHANNEL_CHAT = "channel_chat"
    ASSET = "asset"
    CONTACT = "contact"
    ATTACHMENT = "attachment"


class TagsCondition(str, Enum):
    CONTAINS_ANY = "contains_any"
    CONTAINS_ALL = "contains_all"
    NOT_CONTAIN_ALL = "not_contain_all"
    UNTAGGED = "untagged"
    ANY = "any"


class ProjectStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    DELETED = "deleted"


class SprintStatus(str, Enum):
    ACTIVE = "active"
    PLANNED = "planned"
    COMPLETED = "completed"
    DELETED = "deleted"


class DirectoryRelationType(str, Enum):
    ORDER = "order"
    ORDER_STATUS = "order_status"
    CONTACT = "contact"
    PROJECT = "project"
    TASK = "task"
    CHANNEL_CHAT = "channel_chat"
    ASSET = "asset"
    REQUEST = "request"
    TICKET = "ticket"


class ContactStatusFilter(str, Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    VERIFIED = "verified"
    UNASSEMBLED = "unassembled"


# ---------------------------------------------------------------------------
# Shared HTTP client / error handling
# ---------------------------------------------------------------------------

_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    """Lazily create one shared httpx client so requests reuse pooled TCP/TLS connections
    instead of paying a fresh handshake on every tool call. Never explicitly closed — this
    server runs as a long-lived stdio process, and the socket is reclaimed on exit."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=API_BASE_URL, timeout=60.0, follow_redirects=True)
    return _client


def _parse_retry_after(value: Optional[str], attempt: int) -> float:
    """Parse a Retry-After header, which per RFC 9110 may be delay-seconds OR an HTTP-date.
    Falls back to exponential backoff if the header is absent or unparseable in either form."""
    if value:
        try:
            return float(value)
        except ValueError:
            pass
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            if delay > 0:
                return delay
        except (TypeError, ValueError):
            pass
    return float(2 ** attempt)


async def _send_with_retry(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """Send a request, retrying on 429/5xx with backoff (honoring Retry-After when present).
    Shared by _request() and _upload_file() so both get the same resilience."""
    for attempt in range(MAX_RETRIES + 1):
        response = await client.request(method, path, **kwargs)
        if response.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES:
            await asyncio.sleep(_parse_retry_after(response.headers.get("Retry-After"), attempt))
            continue
        return response
    return response


async def _request(
    method: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    strip_body_none: bool = True,
) -> Any:
    """Reusable async request function used by every tool in this server.

    strip_body_none: when True (default), None-valued body keys are dropped so optional
    fields the caller didn't set aren't sent as explicit nulls. Pass False for tools where
    the caller may deliberately send `null` to clear a field server-side — the caller is
    then responsible for building json_body with only explicitly-set keys (e.g. via
    model_dump(exclude_unset=True)) so unset fields aren't sent as null either.
    """
    _, api_key = _resolve_api_key()

    clean_params = _strip_none(params) if params else None
    clean_body = (_strip_none(json_body) if strip_body_none else json_body) if json_body else None

    headers = {
        "Authorization": api_key,
        "Accept": "application/json",
    }

    response = await _send_with_retry(
        _get_client(), method, path, params=clean_params, json=clean_body, headers=headers
    )
    response.raise_for_status()
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {"raw_response": response.text}


async def _upload_file(path: str, file_path: str) -> Any:
    """Upload a local file to Upservice via multipart/form-data (used by the /v1/files/ endpoints)."""
    _, api_key = _resolve_api_key()
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"No such file: {file_path}")

    headers = {"Authorization": api_key, "Accept": "application/json"}
    filename = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        file_bytes = f.read()

    # Pass raw bytes (not the file handle) so a retry re-sends the same content instead of
    # an exhausted/empty stream.
    response = await _send_with_retry(
        _get_client(), "POST", path, files={"file": (filename, file_bytes)}, headers=headers
    )
    response.raise_for_status()
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {"raw_response": response.text}


def _strip_none(obj: Any) -> Any:
    """Recursively remove keys whose value is None from dicts (leaves lists/values alone)."""
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    return obj


MENTION_HINT = (
    "To mention an employee (so they get notified), use the format @[First Last](employee_id) "
    "with the numeric employee_id from upservice_list_employees — plain @First Last does NOT "
    "create a mention or send a notification. Prefer the `mentions` field over hand-writing this "
    "syntax: put a `{{employee_id}}` placeholder where the mention should appear and it will be "
    "substituted automatically."
)


def _apply_mentions(text: Optional[str], mentions: Optional[List["MentionInput"]]) -> Optional[str]:
    """Replace `{{employee_id}}` placeholders in text with Upservice's @[Name](employee_id) mention syntax."""
    if text is None or not mentions:
        return text
    for m in mentions:
        text = text.replace(f"{{{{{m.employee_id}}}}}", f"@[{m.display_name}]({m.employee_id})")
    return text


def _handle_api_error(e: Exception) -> str:
    """Consistent, actionable error formatting across all tools."""
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        try:
            detail = e.response.json()
        except ValueError:
            detail = e.response.text
        if status == 401:
            return (
                "Error: Authentication failed (401). Check that the API key for this workspace "
                "(UPSERVICE_API_KEY or UPSERVICE_API_KEY_<NAME>) is correct and has not expired. "
                "Detail: " + str(detail)
            )
        if status == 403:
            return f"Error: Permission denied (403). Your API key may lack access to this resource. Detail: {detail}"
        if status == 404:
            return f"Error: Resource not found (404). Double-check the ID you provided. Detail: {detail}"
        if status == 422:
            return f"Error: Validation error (422) - the request payload was rejected. Detail: {detail}"
        if status == 429:
            return "Error: Rate limit exceeded (429). Wait before retrying."
        return f"Error: API request failed with status {status}. Detail: {detail}"
    if isinstance(e, httpx.TimeoutException):
        return "Error: Request to Upservice timed out. Please try again."
    if isinstance(e, RuntimeError):
        return f"Error: {e}"
    return f"Error: Unexpected error occurred: {type(e).__name__}: {e}"


def _ok(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Shared pagination input
# ---------------------------------------------------------------------------

class PaginationInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    limit: Optional[int] = Field(default=25, description="Page size (max 100)", ge=1, le=100)
    offset: Optional[int] = Field(default=0, description="Number of items to skip for pagination", ge=0)


class MentionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: int = Field(..., description="Employee ID to mention (from upservice_list_employees)")
    display_name: str = Field(..., description="Display name to show for the mention, e.g. 'Ivan Ivanov'")


# ===========================================================================
# WORKSPACES
# ===========================================================================

@mcp.tool(
    name="upservice_list_workspaces",
    annotations={"title": "List Configured Upservice Workspaces", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
async def upservice_list_workspaces() -> str:
    """List the Upservice workspaces this server has API keys for, and which one is the default.

    Every other upservice_* tool takes an optional `workspace` argument naming one of these;
    when it's omitted the default workspace is used (if there is one). Makes no API call and
    never returns the keys themselves.

    Returns:
        str: JSON {"workspaces": [names], "default": name or null}
    """
    return _ok({"workspaces": list(WORKSPACES), "default": DEFAULT_WORKSPACE})


# ===========================================================================
# EMPLOYEES
# ===========================================================================

class ListEmployeesInput(PaginationInput):
    pass


@_tool(
    name="upservice_list_employees",
    annotations={"title": "List Upservice Employees", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_employees(params: ListEmployeesInput) -> str:
    """List employees in the Upservice account.

    Args:
        params (ListEmployeesInput):
            - limit (Optional[int]): Page size, 1-100 (default 25)
            - offset (Optional[int]): Items to skip for pagination (default 0)

    Returns:
        str: JSON array/object of employees as returned by the Upservice API
        (fields typically include id, first_name, last_name, email, position, department).

    Error Handling:
        Returns "Error: ..." with an actionable message on failure (see error codes below).
    """
    try:
        data = await _request("GET", "/v1/employees", params=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# PROJECTS
# ===========================================================================

class ListProjectsInput(PaginationInput):
    status: Optional[List[ProjectStatus]] = Field(default=None, description="Filter by project status(es): active, completed, deleted")
    tags_condition: Optional[TagsCondition] = Field(default=None, description="How to combine tags_ids: contains_any, contains_all, not_contain_all, untagged, any")
    tags_ids: Optional[List[str]] = Field(default=None, description="Filter by one or more tag UUIDs")


@_tool(
    name="upservice_list_projects",
    annotations={"title": "List Upservice Projects", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_projects(params: ListProjectsInput) -> str:
    """List projects in the Upservice account.

    Args:
        params (ListProjectsInput): limit (1-100, default 25), offset (default 0), status, tags_condition, tags_ids

    Returns:
        str: JSON list of projects (id, title, managers, members, completed, etc.)
    """
    try:
        p = params.model_dump(exclude={"status", "tags_condition"})
        if params.status:
            p["status"] = [s.value for s in params.status]
        if params.tags_condition:
            p["tags_condition"] = params.tags_condition.value
        data = await _request("GET", "/v1/projects", params=p)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateProjectInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(..., description="Project title", max_length=512)
    managers: List[int] = Field(..., description="Employee IDs who will manage the project (at least 1)", min_length=1)
    members: List[int] = Field(..., description="Employee IDs who will be members of the project (at least 1)", min_length=1)
    extra_fields: Optional[Dict[str, Any]] = Field(
        default=None, description="Additional raw fields to merge into the request body, for advanced/uncommon options documented in the Upservice API."
    )


@_tool(
    name="upservice_create_project",
    annotations={"title": "Create Upservice Project", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_project(params: CreateProjectInput) -> str:
    """Create a new project in Upservice.

    Args:
        params (CreateProjectInput):
            - title (str): Project title
            - managers (List[int]): Employee IDs to assign as project managers
            - members (List[int]): Employee IDs to assign as project members
            - extra_fields (Optional[dict]): Extra raw JSON fields to merge into the body

    Returns:
        str: JSON of the created project record.
    """
    try:
        body = {"title": params.title, "managers": params.managers, "members": params.members}
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request("POST", "/v1/projects", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class ProjectIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    project_id: int = Field(..., description="The Upservice project ID")


@_tool(
    name="upservice_get_project",
    annotations={"title": "Get Upservice Project", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_project(params: ProjectIdInput) -> str:
    """Retrieve a single project by ID.

    Args:
        params (ProjectIdInput): project_id (int)

    Returns:
        str: JSON of the project record, or "Error: Resource not found (404)" if it doesn't exist.
    """
    try:
        data = await _request("GET", f"/v1/projects/{params.project_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateProjectInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    project_id: int = Field(..., description="The Upservice project ID to update")
    title: Optional[str] = Field(default=None, description="New project title", max_length=512)
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_update_project",
    annotations={"title": "Update Upservice Project", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_project(params: UpdateProjectInput) -> str:
    """Update an existing project's fields (e.g. title).

    Args:
        params (UpdateProjectInput): project_id (int), title (optional str), extra_fields (optional dict)

    Returns:
        str: JSON of the updated project record.
    """
    try:
        body: Dict[str, Any] = {}
        if params.title is not None:
            body["title"] = params.title
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request("PUT", f"/v1/projects/{params.project_id}", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_project",
    annotations={"title": "Delete Upservice Project", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_project(params: ProjectIdInput) -> str:
    """Permanently delete a project. This is a destructive operation and cannot be undone.

    Args:
        params (ProjectIdInput): project_id (int)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/projects/{params.project_id}")
        return _ok(data) if data else "Project deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


class SetProjectEmployeesInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    project_id: int = Field(..., description="The Upservice project ID")
    employees: List[int] = Field(..., description="Employee IDs (this REPLACES the current set; Upservice requires at least one)", min_length=1)


@_tool(
    name="upservice_set_project_managers",
    annotations={"title": "Set Upservice Project Managers", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_set_project_managers(params: SetProjectEmployeesInput) -> str:
    """Replace the full set of managers for a project.

    Note: this REPLACES the existing manager list, it does not append to it.

    Args:
        params (SetProjectEmployeesInput): project_id (int), employees (List[int], the new full manager list)

    Returns:
        str: JSON confirmation/updated manager list.
    """
    try:
        data = await _request("POST", f"/v1/projects/{params.project_id}/managers", json_body={"employees": params.employees})
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_set_project_members",
    annotations={"title": "Set Upservice Project Members", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_set_project_members(params: SetProjectEmployeesInput) -> str:
    """Replace the full set of members/guests for a project.

    Note: this REPLACES the existing membership list, it does not append to it.

    Args:
        params (SetProjectEmployeesInput): project_id (int), employees (List[int], the new full member list)

    Returns:
        str: JSON confirmation/updated member list.
    """
    try:
        data = await _request("POST", f"/v1/projects/{params.project_id}/members", json_body={"employees": params.employees})
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_complete_project",
    annotations={"title": "Mark Upservice Project Completed", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_complete_project(params: ProjectIdInput) -> str:
    """Mark a project as completed.

    Args:
        params (ProjectIdInput): project_id (int)

    Returns:
        str: JSON of the updated project record.
    """
    try:
        data = await _request("PUT", f"/v1/projects/{params.project_id}/completed")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# SPRINTS
# ===========================================================================

class ListSprintsInput(PaginationInput):
    project: Optional[List[int]] = Field(default=None, description="Filter by project ID(s)")
    status: Optional[List[SprintStatus]] = Field(default=None, description="Filter by sprint status(es): active, planned, completed, deleted")
    is_lag: Optional[bool] = Field(default=None, description="True: only delayed sprints; False: on-time sprints")


@_tool(
    name="upservice_list_sprints",
    annotations={"title": "List Upservice Sprints", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_sprints(params: ListSprintsInput) -> str:
    """List sprints, optionally filtered by project.

    Args:
        params (ListSprintsInput): limit, offset, project (optional list of IDs), status (optional list), is_lag (optional bool)

    Returns:
        str: JSON list of sprints.
    """
    try:
        p = params.model_dump(exclude={"status"})
        if params.status:
            p["status"] = [s.value for s in params.status]
        data = await _request("GET", "/v1/sprints", params=p)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateSprintInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(..., description="Sprint title", max_length=1024)
    project: int = Field(..., description="Project ID this sprint belongs to")
    date_start: str = Field(..., description="Start date, format YYYY-MM-DD")
    date_end: str = Field(..., description="End date, format YYYY-MM-DD")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_create_sprint",
    annotations={"title": "Create Upservice Sprint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_sprint(params: CreateSprintInput) -> str:
    """Create a new sprint under a project.

    Args:
        params (CreateSprintInput): title, project (int), date_start (YYYY-MM-DD), date_end (YYYY-MM-DD), extra_fields (optional dict)

    Returns:
        str: JSON of the created sprint.
    """
    try:
        body = {
            "title": params.title,
            "project": params.project,
            "date_start": params.date_start,
            "date_end": params.date_end,
        }
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request("POST", "/v1/sprints", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class SprintIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    sprint_id: int = Field(..., description="The Upservice sprint ID")


@_tool(
    name="upservice_get_sprint",
    annotations={"title": "Get Upservice Sprint", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_sprint(params: SprintIdInput) -> str:
    """Retrieve a single sprint by ID.

    Args:
        params (SprintIdInput): sprint_id (int)

    Returns:
        str: JSON of the sprint record.
    """
    try:
        data = await _request("GET", f"/v1/sprints/{params.sprint_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateSprintInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    sprint_id: int = Field(..., description="The Upservice sprint ID to update")
    title: Optional[str] = Field(default=None, description="New sprint title")
    date_start: Optional[str] = Field(default=None, description="New start date, format YYYY-MM-DD")
    date_end: Optional[str] = Field(default=None, description="New end date, format YYYY-MM-DD")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_update_sprint",
    annotations={"title": "Update Upservice Sprint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_sprint(params: UpdateSprintInput) -> str:
    """Update a sprint's title or dates.

    Args:
        params (UpdateSprintInput): sprint_id (int), title/date_start/date_end (all optional), extra_fields (optional dict)

    Returns:
        str: JSON of the updated sprint.
    """
    try:
        body: Dict[str, Any] = {"title": params.title, "date_start": params.date_start, "date_end": params.date_end}
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request("PUT", f"/v1/sprints/{params.sprint_id}", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_sprint",
    annotations={"title": "Delete Upservice Sprint", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_sprint(params: SprintIdInput) -> str:
    """Permanently delete a sprint. This is a destructive operation.

    Args:
        params (SprintIdInput): sprint_id (int)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/sprints/{params.sprint_id}")
        return _ok(data) if data else "Sprint deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_complete_sprint",
    annotations={"title": "Complete Upservice Sprint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_complete_sprint(params: SprintIdInput) -> str:
    """Mark a sprint as completed.

    Args:
        params (SprintIdInput): sprint_id (int)

    Returns:
        str: JSON of the updated sprint.
    """
    try:
        data = await _request("POST", f"/v1/sprints/{params.sprint_id}/complete")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_activate_sprint",
    annotations={"title": "Activate Upservice Sprint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_activate_sprint(params: SprintIdInput) -> str:
    """Activate a sprint (start it).

    Args:
        params (SprintIdInput): sprint_id (int)

    Returns:
        str: JSON of the updated sprint.
    """
    try:
        data = await _request("POST", f"/v1/sprints/{params.sprint_id}/activate")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class AddTasksToSprintInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    sprint_id: int = Field(..., description="The Upservice sprint ID")
    tasks: List[int] = Field(..., description="Task IDs to add to this sprint (at least 1)", min_length=1)


@_tool(
    name="upservice_add_tasks_to_sprint",
    annotations={"title": "Add Tasks To Upservice Sprint", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_add_tasks_to_sprint(params: AddTasksToSprintInput) -> str:
    """Add one or more existing tasks to a sprint.

    Args:
        params (AddTasksToSprintInput): sprint_id (int), tasks (List[int] of task IDs)

    Returns:
        str: JSON list of task IDs now in the sprint.
    """
    try:
        data = await _request("POST", f"/v1/sprints/{params.sprint_id}/add-tasks", json_body={"tasks": params.tasks})
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# TAGS
# ===========================================================================

class ListTagsInput(PaginationInput):
    query: Optional[str] = Field(default=None, description="Free-text search over tag names")


@_tool(
    name="upservice_list_tags",
    annotations={"title": "List Upservice Tags", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_tags(params: ListTagsInput) -> str:
    """List tags defined in the Upservice account, optionally filtered by a search query.

    Args:
        params (ListTagsInput): limit, offset, query (optional str)

    Returns:
        str: JSON list of tags (id, name, color, type).
    """
    try:
        data = await _request("GET", "/v1/tags", params=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateTagInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(..., description="Tag name")
    color: Optional[str] = Field(default=None, description="Tag color (implementation-specific string/hex)")
    type: Optional[TagType] = Field(default=TagType.TEXT, description="Tag value type. Defaults to 'text'.")


@_tool(
    name="upservice_create_tag",
    annotations={"title": "Create Upservice Tag", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_tag(params: CreateTagInput) -> str:
    """Create a new tag definition.

    Args:
        params (CreateTagInput): name (str), color (optional str), type (optional: text|number|address|date|richard)

    Returns:
        str: JSON of the created tag, including its UUID.
    """
    try:
        body = {"name": params.name, "color": params.color, "type": params.type.value if params.type else None}
        data = await _request("POST", "/v1/tags", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateTagInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    tag_id: str = Field(..., description="The tag's UUID")
    name: Optional[str] = Field(default=None, description="New tag name")
    color: Optional[str] = Field(default=None, description="New tag color")


@_tool(
    name="upservice_update_tag",
    annotations={"title": "Update Upservice Tag", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_tag(params: UpdateTagInput) -> str:
    """Update an existing tag's name or color.

    Args:
        params (UpdateTagInput): tag_id (UUID str), name (optional), color (optional)

    Returns:
        str: JSON of the updated tag.
    """
    try:
        body = {"name": params.name, "color": params.color}
        data = await _request("PUT", f"/v1/tags/{params.tag_id}", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_tag",
    annotations={"title": "Delete Upservice Tag", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_tag(params: UpdateTagInput) -> str:
    """Permanently delete a tag definition (removing it from all entities it was applied to).

    Args:
        params (UpdateTagInput): only tag_id is used (UUID str)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/tags/{params.tag_id}")
        return _ok(data) if data else "Tag deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


class AssignTagInput(ToolInput):
    model_config = ConfigDict(extra="forbid")

    tag_id: str = Field(..., description="The tag's UUID")
    entity_id: Union[str, int] = Field(..., description="ID of the entity to tag (UUID string or integer ID depending on entity_type)")
    entity_type: TagEntityType = Field(..., description="Type of entity being tagged: task, channel_chat, asset, contact, or attachment")


@_tool(
    name="upservice_assign_tag",
    annotations={"title": "Assign Upservice Tag", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_assign_tag(params: AssignTagInput) -> str:
    """Assign (attach) a tag to an entity such as a task, chat, asset, contact, or attachment.

    Args:
        params (AssignTagInput): tag_id (UUID), entity_id (UUID or int), entity_type (enum)

    Returns:
        str: JSON confirmation of the assignment.
    """
    try:
        body = {"tag_id": params.tag_id, "entity_id": params.entity_id, "entity_type": params.entity_type.value}
        data = await _request("POST", "/v1/tags/assign", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_unassign_tag",
    annotations={"title": "Unassign Upservice Tag", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_unassign_tag(params: AssignTagInput) -> str:
    """Remove (detach) a tag from an entity.

    Args:
        params (AssignTagInput): tag_id (UUID), entity_id (UUID or int), entity_type (enum)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request(
            "DELETE", f"/v1/tags/assign/{params.entity_type.value}/{params.entity_id}/{params.tag_id}"
        )
        return _ok(data) if data else "Tag unassigned successfully."
    except Exception as e:
        return _handle_api_error(e)


class ListEntityTagsInput(PaginationInput):
    entity_type: TagEntityType = Field(..., description="Type of entity: task, channel_chat, asset, contact, or attachment")
    entity_id: Union[str, int] = Field(..., description="ID of the entity (UUID string or integer ID depending on entity_type)")


@_tool(
    name="upservice_list_entity_tags",
    annotations={"title": "List Upservice Entity Tags", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_entity_tags(params: ListEntityTagsInput) -> str:
    """List the tags currently assigned to one entity (task, chat, asset, contact, or attachment).

    Args:
        params (ListEntityTagsInput): entity_type (enum), entity_id (UUID or int), limit, offset

    Returns:
        str: JSON page of tags (id, name, color, type) — same fields as upservice_list_tags.
    """
    try:
        data = await _request(
            "GET",
            f"/v1/tags/entities/{params.entity_type.value}/{params.entity_id}",
            params=params.model_dump(exclude={"entity_type", "entity_id"}),
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# TASKS
# ===========================================================================

class ListTasksInput(PaginationInput):
    kind: Optional[TaskKind] = Field(default=None, description="Filter by task kind. If omitted, only task, meeting, agreement, acquaintance and agreement_task are returned.")
    project: Optional[List[int]] = Field(default=None, description="Filter by project ID(s)")
    author: Optional[int] = Field(default=None, description="Filter by author employee ID")
    responsible: Optional[int] = Field(default=None, description="Filter by responsible employee ID")
    created_at_gte: Optional[str] = Field(default=None, description="Created at (from), ISO 8601")
    created_at_lte: Optional[str] = Field(default=None, description="Created at (to), ISO 8601")
    completed_at_gte: Optional[str] = Field(default=None, description="Completed at (from), ISO 8601")
    completed_at_lte: Optional[str] = Field(default=None, description="Completed at (to), ISO 8601")
    date_start_gte: Optional[str] = Field(default=None, description="Start date (from), ISO 8601")
    date_start_lte: Optional[str] = Field(default=None, description="Start date (to), ISO 8601")
    date_end_gte: Optional[str] = Field(default=None, description="Due date (from), ISO 8601")
    date_end_lte: Optional[str] = Field(default=None, description="Due date (to), ISO 8601")
    tags_ids: Optional[List[str]] = Field(default=None, description="Filter by one or more tag UUIDs")
    tags_condition: Optional[TagsCondition] = Field(default=None, description="How to combine tags_ids: contains_any, contains_all, not_contain_all, untagged, any")
    status: Optional[List[TaskStatus]] = Field(default=None, description="Filter by task status. Pass a single value (see the tool description for why lists of 2+ are rejected): todo, notassigned, backlog, progress, review, completed, cancelled, rejected, deleted, pending, outdated, ai, onhold")
    sprint_id: Optional[List[int]] = Field(default=None, description="Filter by sprint ID. Pass a single value (see the tool description for why lists of 2+ are rejected). Cannot be combined with without_sprint=true.")
    without_sprint: Optional[bool] = Field(default=None, description="true = only tasks with no sprint, false = only tasks that have a sprint, omit = don't filter by sprint presence. true cannot be combined with sprint_id.")


@_tool(
    name="upservice_list_tasks",
    annotations={"title": "List Upservice Tasks", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_tasks(params: ListTasksInput) -> str:
    """List/search tasks with optional filters for kind, project, author, responsible, status, sprint, date ranges, and tags.

    `status` and `sprint_id` are lists in the API schema and documented as OR, but the live
    API (verified 2026-10-16) applies only the LAST repeated value — status=["backlog",
    "review"] silently returns just the review tasks. To avoid wrong results, this tool
    rejects lists of 2+ values for either filter; call it once per value and merge.
    `without_sprint=true` returns only tasks with no sprint, `without_sprint=false` only
    tasks that have one. `without_sprint=true` together with `sprint_id` is rejected before
    the request is sent (documented as 422, the live API answers 500). Accounts can have
    100k+ tasks — narrow with status/project/sprint/date filters rather than paging through
    everything. Note that `work_log_total` is always 0 in this list; use
    upservice_get_task or upservice_get_task_worklog for logged time.

    Args:
        params (ListTasksInput): limit, offset, kind, project, author, responsible, status,
            sprint_id, without_sprint, created_at_gte/lte, completed_at_gte/lte,
            date_start_gte/lte, date_end_gte/lte, tags_ids, tags_condition
            (all optional except pagination defaults)

    Returns:
        str: JSON list of tasks matching the filters.
    """
    if params.without_sprint and params.sprint_id:
        return "Error: without_sprint=true cannot be combined with sprint_id. Pass one or the other."
    multi = [name for name in ("status", "sprint_id") if len(getattr(params, name) or []) > 1]
    if multi:
        return (
            f"Error: pass a single value for {', '.join(multi)}. The live Upservice API applies only the "
            "last of several values (not OR as documented), so a multi-value filter would return wrong "
            "results. Call upservice_list_tasks once per value and merge."
        )
    try:
        p = params.model_dump(exclude={"kind", "tags_condition", "status"})
        if params.kind:
            p["kind"] = params.kind.value
        if params.tags_condition:
            p["tags_condition"] = params.tags_condition.value
        if params.status:
            p["status"] = [s.value for s in params.status]
        data = await _request("GET", "/v1/tasks", params=p)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateTaskInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(..., description="Task title", min_length=2, max_length=512)
    kind: TaskKind = Field(default=TaskKind.TASK, description="Task type. Defaults to 'task'.")
    description: Optional[str] = Field(default=None, description=f"Task description. {MENTION_HINT}")
    project: Optional[int] = Field(default=None, description="Project ID")
    sprint: Optional[int] = Field(default=None, description="Sprint ID")
    responsible: Optional[int] = Field(default=None, description="Employee ID of the responsible person (mutually exclusive with responsible_departments)")
    responsible_departments: Optional[List[int]] = Field(default=None, description="Department IDs (only for kind=task/agreement_task; mutually exclusive with responsible)")
    estimation: Optional[int] = Field(default=None, description="Planned effort in minutes", ge=0)
    date_start: Optional[str] = Field(default=None, description="Start date, ISO 8601 (required for kind=meeting)")
    date_end: Optional[str] = Field(default=None, description="Due date, ISO 8601 (required for kind=task/meeting/agreement/agreement_task; optional for ticket)")
    file_list: Optional[List[Union[int, str]]] = Field(default=None, description="Attachment IDs (int) or uploaded file UUIDs (str) to attach")
    mentions: Optional[List[MentionInput]] = Field(default=None, description="Employees to mention in `description`. Put a `{{employee_id}}` placeholder in the description text for each mention; it will be substituted with the correct @[Name](id) syntax.")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields (e.g. tags, co_responsibles, priority) to merge into the request body")


@_tool(
    name="upservice_create_task",
    annotations={"title": "Create Upservice Task", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_task(params: CreateTaskInput) -> str:
    """Create a new task (or meeting/agreement/ticket, depending on `kind`).

    Args:
        params (CreateTaskInput): title, kind, description, project, sprint, responsible,
            responsible_departments, estimation (minutes), date_start, date_end, file_list, mentions, extra_fields

    Returns:
        str: JSON of the created task record, including its ID.

    Examples:
        - "Create a task 'Fix login bug' in project 42, due 2026-08-01" ->
          title="Fix login bug", project=42, date_end="2026-08-01T00:00:00Z"
        - "Create a task and mention Ivan (employee_id 115768) in the description" ->
          description="cc {{115768}}", mentions=[{"employee_id": 115768, "display_name": "Ivan Ivanov"}]
    """
    try:
        body = params.model_dump(exclude={"extra_fields", "mentions"})
        body["kind"] = params.kind.value
        if params.extra_fields:
            body.update(params.extra_fields)
        # Apply after extra_fields so a caller can't accidentally clobber the substituted
        # mention text by also passing a raw "description" in extra_fields.
        body["description"] = _apply_mentions(params.description, params.mentions)
        data = await _request("POST", "/v1/tasks", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class TaskIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(..., description="The Upservice task ID")


@_tool(
    name="upservice_get_task",
    annotations={"title": "Get Upservice Task", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_task(params: TaskIdInput) -> str:
    """Retrieve full details for a single task by ID.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON of the task record.
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateTaskInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    task_id: int = Field(..., description="The Upservice task ID to update")
    title: Optional[str] = Field(default=None, description="New task title", min_length=2, max_length=512)
    description: Optional[str] = Field(default=None, description=f"New description. Omit to leave unchanged; pass an empty string to clear if supported. {MENTION_HINT}")
    date_start: Optional[str] = Field(default=None, description="New start date, ISO 8601")
    date_end: Optional[str] = Field(default=None, description="New due date, ISO 8601")
    responsible: Optional[int] = Field(default=None, description="New responsible employee ID")
    mentions: Optional[List[MentionInput]] = Field(default=None, description="Employees to mention in `description`. Put a `{{employee_id}}` placeholder in the description text for each mention; it will be substituted with the correct @[Name](id) syntax.")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_update_task",
    annotations={"title": "Update Upservice Task", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_task(params: UpdateTaskInput) -> str:
    """Partially update a task's fields (title, description, dates, responsible, etc).

    Only fields you provide are changed; omitted fields are left unchanged.

    Args:
        params (UpdateTaskInput): task_id (int) plus any fields to change, mentions (for description), and extra_fields for anything not explicitly modeled

    Returns:
        str: JSON of the updated task record.
    """
    try:
        body = params.model_dump(exclude={"task_id", "extra_fields", "mentions"})
        if params.extra_fields:
            body.update(params.extra_fields)
        # Apply after extra_fields so a caller can't accidentally clobber the substituted
        # mention text by also passing a raw "description" in extra_fields.
        if params.description is not None:
            body["description"] = _apply_mentions(params.description, params.mentions)
        data = await _request("PATCH", f"/v1/tasks/{params.task_id}", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_task",
    annotations={"title": "Delete Upservice Task", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_task(params: TaskIdInput) -> str:
    """Permanently delete a task. This is a destructive operation and cannot be undone.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/tasks/{params.task_id}")
        return _ok(data) if data else "Task deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_get_task_attachments",
    annotations={"title": "Get Upservice Task Attachments", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_task_attachments(params: TaskIdInput) -> str:
    """List file attachments on a task.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON list of attachments (id, filename, url, etc. - use upservice_get_file_url for a fresh download link).
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}/attachments")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateTaskStatusInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    task_id: int = Field(..., description="The Upservice task ID")
    status: TaskStatus = Field(..., description="New status: one of todo, backlog, notassigned, progress, review, completed, cancelled, rejected, deleted, pending, outdated, ai, onhold")
    reason: Optional[str] = Field(default=None, description="Reason/comment, typically required when cancelling/rejecting", min_length=4, max_length=2048)


@_tool(
    name="upservice_update_task_status",
    annotations={"title": "Update Upservice Task Status", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_task_status(params: UpdateTaskStatusInput) -> str:
    """Change a task's status (e.g. mark as completed, cancelled, in progress).

    Args:
        params (UpdateTaskStatusInput): task_id (int), status (enum), reason (optional str, needed for cancel/reject)

    Returns:
        str: JSON of the updated task.
    """
    try:
        body = {"status": params.status.value, "reason": params.reason}
        data = await _request("PUT", f"/v1/tasks/{params.task_id}/status", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateTaskEstimationInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(..., description="The Upservice task ID")
    estimation: int = Field(..., description="Planned effort in minutes", ge=0)


@_tool(
    name="upservice_update_task_estimation",
    annotations={"title": "Update Upservice Task Estimation", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_task_estimation(params: UpdateTaskEstimationInput) -> str:
    """Set the planned-effort estimate for a task, in minutes.

    Args:
        params (UpdateTaskEstimationInput): task_id (int), estimation (int, minutes)

    Returns:
        str: JSON of the updated task.
    """
    try:
        data = await _request("PUT", f"/v1/tasks/{params.task_id}/estimation", json_body={"estimation": params.estimation})
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class GetTaskWorklogInput(PaginationInput):
    task_id: int = Field(..., description="The Upservice task ID")


@_tool(
    name="upservice_get_task_worklog",
    annotations={"title": "Get Upservice Task Worklog", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_task_worklog(params: GetTaskWorklogInput) -> str:
    """List the worklog entries (logged actual effort) on a task, one page at a time.

    This is a flat list of entries: there are no per-employee or per-period aggregates, so
    sum or group `value` client-side. The sum of `value` across all pages matches
    `work_log_total` on the task card.

    Args:
        params (GetTaskWorklogInput): task_id (int), limit (1-100, default 25), offset (default 0)

    Returns:
        str: JSON page (count, next, previous, results) of worklog entries (id, employee,
            value in minutes, started_at, description, description_text, kind).
    """
    try:
        data = await _request(
            "GET", f"/v1/tasks/{params.task_id}/worklog", params=params.model_dump(exclude={"task_id"})
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateTaskWorklogInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(..., description="The Upservice task ID")
    value: int = Field(..., description="Actual effort logged, in minutes", ge=0)


@_tool(
    name="upservice_update_task_worklog",
    annotations={"title": "Log Upservice Task Worklog", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_update_task_worklog(params: UpdateTaskWorklogInput) -> str:
    """Log actual effort (worklog) spent on a task, in minutes.

    Args:
        params (UpdateTaskWorklogInput): task_id (int), value (int, minutes of actual effort)

    Returns:
        str: JSON of the updated task/worklog.
    """
    try:
        data = await _request("POST", f"/v1/tasks/{params.task_id}/worklog", json_body={"value": params.value})
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class AgreementActionInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    task_id: int = Field(..., description="The Upservice task ID (should be an agreement/agreement_task)")
    action: AgreementAction = Field(..., description="One of: progress, approved, rejected")
    rejection_reason: Optional[str] = Field(default=None, description="Required when action='rejected'", min_length=4)
    date_end: Optional[str] = Field(default=None, description="Optional new deadline when action='progress'")


@_tool(
    name="upservice_task_agreement_action",
    annotations={"title": "Perform Upservice Task Agreement Action", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_task_agreement_action(params: AgreementActionInput) -> str:
    """Advance an agreement/approval workflow step on a task: progress it, approve it, or reject it.

    Args:
        params (AgreementActionInput): task_id (int), action (progress|approved|rejected),
            rejection_reason (required if action='rejected'), date_end (optional, used with 'progress')

    Returns:
        str: JSON of the updated agreement state.
    """
    try:
        body = {
            "action": params.action.value,
            "rejection_reason": params.rejection_reason,
            "date_end": params.date_end,
        }
        data = await _request("PUT", f"/v1/tasks/{params.task_id}/agreement-action", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_get_agreement_steps",
    annotations={"title": "Get Upservice Task Agreement Steps", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_agreement_steps(params: TaskIdInput) -> str:
    """List the approval/agreement steps and their statuses for a task.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON list of agreement steps.
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}/agreement-steps")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_get_task_co_responsibles",
    annotations={"title": "Get Upservice Task Co-Responsibles", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_task_co_responsibles(params: TaskIdInput) -> str:
    """List the co-responsible employees assigned to a task.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON list of co-responsible employees.
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}/co-responsibles")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_get_agreement_sheet",
    annotations={"title": "Get Upservice Task Agreement Sheet", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_agreement_sheet(params: TaskIdInput) -> str:
    """Get the agreement sheet (approval status and attachments) for a task.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON with status and attachments for the agreement.
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}/agreement-sheet")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_get_acquaintance_sheet",
    annotations={"title": "Get Upservice Task Acquaintance Sheet", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_acquaintance_sheet(params: TaskIdInput) -> str:
    """Get the acquaintance sheet (who has read/acknowledged) for a task of kind 'acquaintance'.

    Args:
        params (TaskIdInput): task_id (int)

    Returns:
        str: JSON with acknowledgement status per employee.
    """
    try:
        data = await _request("GET", f"/v1/tasks/{params.task_id}/acquaintance-sheet")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# DIRECTORIES (custom reference lists, e.g. assets/contacts catalogs)
# ===========================================================================

class ListDirectoriesInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    parent: Optional[int] = Field(default=None, description="Parent directory ID. Use 0 for root directories.")
    search: Optional[str] = Field(default=None, description="Search by directory title")
    id: Optional[List[int]] = Field(default=None, description="Filter by directory IDs")
    manager: Optional[List[int]] = Field(default=None, description="Filter by manager employee IDs")


@_tool(
    name="upservice_list_directories",
    annotations={"title": "List Upservice Directories", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_directories(params: ListDirectoriesInput) -> str:
    """List custom directories (reference catalogs, e.g. assets, contacts) defined in the account.

    Note: this endpoint has no pagination in the Upservice API; it returns all matching directories.

    Args:
        params (ListDirectoriesInput): parent, search, id, manager (all optional)

    Returns:
        str: JSON list of directories.
    """
    try:
        data = await _request("GET", "/v1/directories", params=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateDirectoryInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(..., description="Directory title", max_length=255)
    manager_id: int = Field(..., description="Employee ID of the directory manager")
    parent_id: Optional[int] = Field(default=None, description="Parent directory ID, for nested directories")


@_tool(
    name="upservice_create_directory",
    annotations={"title": "Create Upservice Directory", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_directory(params: CreateDirectoryInput) -> str:
    """Create a new custom directory (reference catalog).

    Args:
        params (CreateDirectoryInput): title, manager_id (int), parent_id (optional int)

    Returns:
        str: JSON of the created directory.
    """
    try:
        body = {"title": params.title, "manager_id": params.manager_id, "parent_id": params.parent_id}
        data = await _request("POST", "/v1/directories", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class DirectoryIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    directory_id: int = Field(..., description="The Upservice directory ID")


@_tool(
    name="upservice_get_directory",
    annotations={"title": "Get Upservice Directory", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_directory(params: DirectoryIdInput) -> str:
    """Retrieve a single directory by ID.

    Args:
        params (DirectoryIdInput): directory_id (int)

    Returns:
        str: JSON of the directory record.
    """
    try:
        data = await _request("GET", f"/v1/directories/{params.directory_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateDirectoryInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    directory_id: int = Field(..., description="The Upservice directory ID to update")
    title: Optional[str] = Field(default=None, description="New directory title")
    manager_id: Optional[int] = Field(default=None, description="New manager employee ID")


@_tool(
    name="upservice_update_directory",
    annotations={"title": "Update Upservice Directory", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_directory(params: UpdateDirectoryInput) -> str:
    """Update a directory's title or manager.

    Args:
        params (UpdateDirectoryInput): directory_id (int), title (optional), manager_id (optional)

    Returns:
        str: JSON of the updated directory.
    """
    try:
        body = {"title": params.title, "manager_id": params.manager_id}
        data = await _request("PUT", f"/v1/directories/{params.directory_id}", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_directory",
    annotations={"title": "Delete Upservice Directory", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_directory(params: DirectoryIdInput) -> str:
    """Permanently delete a directory (and, depending on account settings, its records). Destructive operation.

    Args:
        params (DirectoryIdInput): directory_id (int)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/directories/{params.directory_id}")
        return _ok(data) if data else "Directory deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


# ---- Directory records ----

class ListDirectoryRecordsInput(PaginationInput):
    category: Optional[List[int]] = Field(default=None, description="Filter by directory (category) ID(s)")
    responsible: Optional[List[int]] = Field(default=None, description="Filter by responsible employee ID(s)")
    creator: Optional[List[int]] = Field(default=None, description="Filter by creator employee ID(s)")
    search: Optional[str] = Field(default=None, description="Search by record title or content")
    id: Optional[List[int]] = Field(default=None, description="Filter by record IDs")
    tags_ids: Optional[List[str]] = Field(default=None, description="Filter by one or more tag UUIDs")
    tags_condition: Optional[TagsCondition] = Field(default=None, description="How to combine tags_ids: contains_any, contains_all, not_contain_all, untagged, any")
    date_end_gte: Optional[str] = Field(default=None, description="Expiration date (from), ISO 8601")
    date_end_lte: Optional[str] = Field(default=None, description="Expiration date (to), ISO 8601")
    is_subscribed: Optional[bool] = Field(default=None, description="Filter by subscription status")


@_tool(
    name="upservice_list_directory_records",
    annotations={"title": "List Upservice Directory Records", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_directory_records(params: ListDirectoryRecordsInput) -> str:
    """List records within directories, optionally filtered to one or more directories.

    Args:
        params (ListDirectoryRecordsInput): limit, offset, category, responsible, creator, search,
            id, tags_ids, tags_condition, date_end_gte/lte, is_subscribed (all optional)

    Returns:
        str: JSON list of directory records.
    """
    try:
        p = params.model_dump(exclude={"tags_condition"})
        if params.tags_condition:
            p["tags_condition"] = params.tags_condition.value
        data = await _request("GET", "/v1/directory-records", params=p)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateDirectoryRecordInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(..., description="Record title", max_length=250)
    category: int = Field(..., description="Directory ID this record belongs to")
    responsible: int = Field(..., description="Responsible employee ID")
    description: Optional[str] = Field(default=None, description="Record description (plain text)")
    inventory_number: Optional[str] = Field(default=None, description="Inventory number, if applicable", max_length=25)
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_create_directory_record",
    annotations={"title": "Create Upservice Directory Record", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_directory_record(params: CreateDirectoryRecordInput) -> str:
    """Create a new record within a directory (e.g. an asset or contact entry).

    Args:
        params (CreateDirectoryRecordInput): title, category (directory ID), responsible (employee ID),
            description (optional), inventory_number (optional), extra_fields (optional dict)

    Returns:
        str: JSON of the created record.
    """
    try:
        body = params.model_dump(exclude={"extra_fields"})
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request("POST", "/v1/directory-records", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class RecordIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    record_id: int = Field(..., description="The Upservice directory record ID")


@_tool(
    name="upservice_get_directory_record",
    annotations={"title": "Get Upservice Directory Record", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_directory_record(params: RecordIdInput) -> str:
    """Retrieve a single directory record by ID.

    Args:
        params (RecordIdInput): record_id (int)

    Returns:
        str: JSON of the record.
    """
    try:
        data = await _request("GET", f"/v1/directory-records/{params.record_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateDirectoryRecordInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    record_id: int = Field(..., description="The Upservice directory record ID to update")
    title: Optional[str] = Field(default=None, description="New title")
    responsible: Optional[int] = Field(default=None, description="New responsible employee ID. Omit to leave unchanged; pass null to clear.")
    description: Optional[str] = Field(default=None, description="New description")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields to merge into the request body")


@_tool(
    name="upservice_update_directory_record",
    annotations={"title": "Update Upservice Directory Record", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_directory_record(params: UpdateDirectoryRecordInput) -> str:
    """Partially update a directory record's fields.

    Only fields you explicitly pass are sent — an omitted field is left unchanged, while an
    explicit `null` (e.g. responsible=null) is sent as-is and clears that field server-side.

    Args:
        params (UpdateDirectoryRecordInput): record_id (int) plus any fields to change, extra_fields for the rest

    Returns:
        str: JSON of the updated record.
    """
    try:
        body = params.model_dump(exclude={"record_id", "extra_fields"}, exclude_unset=True)
        if params.extra_fields:
            body.update(params.extra_fields)
        data = await _request(
            "PATCH", f"/v1/directory-records/{params.record_id}", json_body=body, strip_body_none=False
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_delete_directory_record",
    annotations={"title": "Delete Upservice Directory Record", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_delete_directory_record(params: RecordIdInput) -> str:
    """Permanently delete a directory record. Destructive operation.

    Args:
        params (RecordIdInput): record_id (int)

    Returns:
        str: JSON confirmation, or "Error: ..." on failure.
    """
    try:
        data = await _request("DELETE", f"/v1/directory-records/{params.record_id}")
        return _ok(data) if data else "Directory record deleted successfully."
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_list_directory_record_relations",
    annotations={"title": "List Upservice Directory Record Relations", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_directory_record_relations(params: RecordIdInput) -> str:
    """List the entities (tasks, orders, projects, etc.) linked/related to a directory record.

    Args:
        params (RecordIdInput): record_id (int)

    Returns:
        str: JSON list of related entities, grouped by relation type.
    """
    try:
        data = await _request("GET", f"/v1/directory-records/{params.record_id}/relations")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class RelationChangeItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rel_type: DirectoryRelationType = Field(..., description="Type of related entity: order, order_status, contact, project, task, channel_chat, asset, request, or ticket")
    relation_ids: List[Union[int, str]] = Field(..., description="IDs of the related entities to add/remove", min_length=1)
    is_delete: bool = Field(default=False, description="If true, removes these relations instead of adding them")


class BulkUpdateRelationsInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    record_id: int = Field(..., description="The Upservice directory record ID")
    relations: List[RelationChangeItem] = Field(..., description="List of relation changes to apply (add or remove)", min_length=1)


@_tool(
    name="upservice_bulk_update_directory_relations",
    annotations={"title": "Bulk Update Upservice Directory Record Relations", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_bulk_update_directory_relations(params: BulkUpdateRelationsInput) -> str:
    """Add or remove multiple links between a directory record and other entities (tasks, projects, orders, etc.) in one call.

    Args:
        params (BulkUpdateRelationsInput): record_id (int), relations (list of {rel_type, relation_ids, is_delete})

    Returns:
        str: JSON confirmation of the applied relation changes.
    """
    try:
        body = {"relations": [r.model_dump(mode="json") for r in params.relations]}
        data = await _request("POST", f"/v1/directory-records/{params.record_id}/relations/bulk-update", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# CONTACTS
# ===========================================================================

class ListContactsInput(PaginationInput):
    search: Optional[str] = Field(default=None, description="Search contacts by name, email, phone, or chat text")
    id: Optional[List[int]] = Field(default=None, description="Filter by contact ID. Pass a single value (see the tool description).")
    status: Optional[List[ContactStatusFilter]] = Field(default=None, description="Filter by status: active, archived, verified, unassembled. Pass a single value (see the tool description).")
    responsible: Optional[List[int]] = Field(default=None, description="Filter by responsible employee ID. Pass a single value (see the tool description).")
    company: Optional[List[int]] = Field(default=None, description="Filter by contact company ID. Pass a single value (see the tool description).")
    is_individual: Optional[bool] = Field(default=None, description="Filter by the individual-company flag")
    is_archived: Optional[bool] = Field(default=None, description="Filter by the archived flag")
    is_offline: Optional[bool] = Field(default=None, description="true = only contacts without a linked employee")
    created_at_gte: Optional[str] = Field(default=None, description="Created at (from), ISO 8601")
    created_at_lte: Optional[str] = Field(default=None, description="Created at (to), ISO 8601")
    channel: Optional[List[int]] = Field(default=None, description="Filter by channel ID. Pass a single value (see the tool description).")
    channel_kind: Optional[List[str]] = Field(default=None, description="Filter by channel kind (e.g. email). Pass a single value (see the tool description).")
    tags_condition: Optional[TagsCondition] = Field(default=None, description="How to combine tags_ids: contains_any, contains_all, not_contain_all, untagged, any")
    tags_ids: Optional[List[str]] = Field(default=None, description="Filter by one or more tag UUIDs")


@_tool(
    name="upservice_list_contacts",
    annotations={"title": "List Upservice Contacts", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_contacts(params: ListContactsInput) -> str:
    """List/search contacts with optional filters. Only contacts visible to the API key are returned.

    `id`, `status`, `responsible`, `company`, `channel` and `channel_kind` are lists in the API
    schema, but the live API (verified 2026-11-05) applies only the LAST repeated value — e.g.
    status=["active", "archived"] silently returns just the archived contacts. To avoid wrong
    results, this tool rejects lists of 2+ values for those filters; call it once per value
    and merge. `tags_ids` is not affected and accepts several UUIDs.

    Args:
        params (ListContactsInput): limit, offset, search, id, status, responsible, company,
            is_individual, is_archived, is_offline, created_at_gte/lte, channel, channel_kind,
            tags_condition, tags_ids (all optional except pagination defaults)

    Returns:
        str: JSON page (count, next, previous, results) of contacts (id, names, emails, phones,
            position, status, is_archived, company, responsible, chats, created_at).
    """
    multi = [
        name for name in ("id", "status", "responsible", "company", "channel", "channel_kind")
        if len(getattr(params, name) or []) > 1
    ]
    if multi:
        return (
            f"Error: pass a single value for {', '.join(multi)}. The live Upservice API applies only the "
            "last of several values, so a multi-value filter would return wrong results. Call "
            "upservice_list_contacts once per value and merge."
        )
    try:
        p = params.model_dump(exclude={"status", "tags_condition"})
        if params.status:
            p["status"] = [st.value for st in params.status]
        if params.tags_condition:
            p["tags_condition"] = params.tags_condition.value
        data = await _request("GET", "/v1/contacts", params=p)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class ContactIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    contact_id: int = Field(..., description="The Upservice contact ID")


@_tool(
    name="upservice_get_contact",
    annotations={"title": "Get Upservice Contact", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_contact(params: ContactIdInput) -> str:
    """Get a single contact by ID.

    Args:
        params (ContactIdInput): contact_id (int)

    Returns:
        str: JSON of the contact (id, names, emails, phones, position, status, is_archived,
            company, responsible, chats, created_at).
    """
    try:
        data = await _request("GET", f"/v1/contacts/{params.contact_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class CreateContactInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    first_name: str = Field(..., description="Contact first name", min_length=1, max_length=255)
    last_name: Optional[str] = Field(default=None, description="Last name", max_length=255)
    middle_name: Optional[str] = Field(default=None, description="Middle name", max_length=255)
    emails: Optional[List[str]] = Field(default=None, description="Email addresses")
    phones: Optional[List[str]] = Field(default=None, description="Phone numbers")
    position: Optional[str] = Field(default=None, description="Job position")
    birthday: Optional[str] = Field(default=None, description="Birthday, YYYY-MM-DD")
    responsible: Optional[int] = Field(default=None, description="Responsible employee ID")
    company: Optional[int] = Field(default=None, description="Existing contact company ID to attach")
    company_is_individual: Optional[bool] = Field(default=None, description="Create an individual company when `company` is omitted (the server defaults to an individual company)")
    company_title: Optional[str] = Field(default=None, description="Title of a new contact company to create and attach", max_length=512)
    company_vat_number: Optional[str] = Field(default=None, description="VAT number of the new contact company", max_length=127)


@_tool(
    name="upservice_create_contact",
    annotations={"title": "Create Upservice Contact", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_contact(params: CreateContactInput) -> str:
    """Create a new contact. Pass `company` (existing ID) or `company_title` to attach a company.

    Args:
        params (CreateContactInput): first_name (required), last_name, middle_name, emails, phones,
            position, birthday, responsible, company, company_is_individual, company_title,
            company_vat_number

    Returns:
        str: JSON of the created contact, including its ID.
    """
    try:
        data = await _request("POST", "/v1/contacts", json_body=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UpdateContactInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    contact_id: int = Field(..., description="The Upservice contact ID to update")
    first_name: Optional[str] = Field(default=None, description="New first name", min_length=1, max_length=255)
    last_name: Optional[str] = Field(default=None, description="New last name", max_length=255)
    middle_name: Optional[str] = Field(default=None, description="New middle name", max_length=255)
    emails: Optional[List[str]] = Field(default=None, description="New full list of email addresses (replaces the current list)")
    phones: Optional[List[str]] = Field(default=None, description="New full list of phone numbers (replaces the current list)")
    position: Optional[str] = Field(default=None, description="New job position")
    birthday: Optional[str] = Field(default=None, description="New birthday, YYYY-MM-DD")
    responsible: Optional[int] = Field(default=None, description="New responsible employee ID")
    company: Optional[int] = Field(default=None, description="Contact company ID. Omit to leave unchanged; pass null to detach the company (when the server allows it).")


@_tool(
    name="upservice_update_contact",
    annotations={"title": "Update Upservice Contact", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_update_contact(params: UpdateContactInput) -> str:
    """Partially update a contact's fields.

    Only fields you explicitly pass are sent — an omitted field is left unchanged, while an
    explicit `null` (e.g. company=null) is sent as-is.

    Args:
        params (UpdateContactInput): contact_id (int) plus any fields to change

    Returns:
        str: JSON of the updated contact.
    """
    try:
        body = params.model_dump(exclude={"contact_id"}, exclude_unset=True)
        data = await _request(
            "PATCH", f"/v1/contacts/{params.contact_id}", json_body=body, strip_body_none=False
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_archive_contact",
    annotations={"title": "Archive Upservice Contact", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_archive_contact(params: ContactIdInput) -> str:
    """Archive a contact. It can be brought back with upservice_restore_contact.

    Args:
        params (ContactIdInput): contact_id (int)

    Returns:
        str: JSON of the archived contact.
    """
    try:
        data = await _request("POST", f"/v1/contacts/{params.contact_id}/archive")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


@_tool(
    name="upservice_restore_contact",
    annotations={"title": "Restore Upservice Contact", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_restore_contact(params: ContactIdInput) -> str:
    """Restore an archived contact.

    Args:
        params (ContactIdInput): contact_id (int)

    Returns:
        str: JSON of the restored contact.
    """
    try:
        data = await _request("POST", f"/v1/contacts/{params.contact_id}/restore")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# PIPELINES (sales funnels)
# ===========================================================================

class ListPipelinesInput(PaginationInput):
    pass


@_tool(
    name="upservice_list_pipelines",
    annotations={"title": "List Upservice Pipelines", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_pipelines(params: ListPipelinesInput) -> str:
    """List the workspace's sales funnels (pipelines), each with its statuses (stages).

    Args:
        params (ListPipelinesInput): limit (1-100, default 25), offset (default 0)

    Returns:
        str: JSON page (count, next, previous, results) of pipelines (id, name, is_default,
            restrict_transitions, forbid_entity_duplication, statuses[id, name, color,
            sort_order, status_type, collect_failure_reason]).
    """
    try:
        data = await _request("GET", "/v1/pipelines", params=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class PipelineIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    pipeline_id: int = Field(..., description="The Upservice pipeline (sales funnel) ID")


@_tool(
    name="upservice_get_pipeline",
    annotations={"title": "Get Upservice Pipeline", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_pipeline(params: PipelineIdInput) -> str:
    """Get a single sales funnel (pipeline) with its statuses (stages).

    There is no separate statuses endpoint — statuses come inside the pipeline object.

    Args:
        params (PipelineIdInput): pipeline_id (int)

    Returns:
        str: JSON of the pipeline (id, name, is_default, restrict_transitions,
            forbid_entity_duplication, statuses[id, name, color, sort_order, status_type,
            collect_failure_reason]).
    """
    try:
        data = await _request("GET", f"/v1/pipelines/{params.pipeline_id}")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ===========================================================================
# CHANNELS / MESSAGES / FILES
# ===========================================================================

class ListChatMessagesInput(PaginationInput):
    chat_uuids: List[str] = Field(..., description="One or more chat room UUIDs to load messages for", min_length=1)
    channel_id: str = Field(..., description="Messenger channel UUID (internal channel id) that the chat rooms belong to")
    thread_ids: Optional[List[str]] = Field(default=None, description="Filter to specific thread IDs within the chats")
    language: Optional[str] = Field(default=None, description="Language code for localized message rendering, if supported")
    sender_id: Optional[int] = Field(default=None, description="Filter to messages from a specific sender/employee ID")
    message_kind: Optional[str] = Field(default=None, description="Filter by message kind, if supported by the account")


@_tool(
    name="upservice_list_chat_messages",
    annotations={"title": "List Upservice Chat Messages", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_list_chat_messages(params: ListChatMessagesInput) -> str:
    """Load messages from one or more Upservice chat rooms.

    Args:
        params (ListChatMessagesInput): chat_uuids (required list), channel_id (required), limit, offset, thread_ids, language, sender_id, message_kind (all optional)

    Returns:
        str: JSON list of messages.
    """
    try:
        data = await _request("GET", "/v1/channels/messages", params=params.model_dump())
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class GetChatMessagesInput(PaginationInput):
    channel_unique_identifier: str = Field(..., description="The channel's unique identifier")
    room_uuid: str = Field(..., description="The chat room UUID within the channel")


@_tool(
    name="upservice_get_chat_messages",
    annotations={"title": "Get Upservice Channel Chat Messages", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_chat_messages(params: GetChatMessagesInput) -> str:
    """Get messages for a specific chat room within a specific channel.

    Args:
        params (GetChatMessagesInput): channel_unique_identifier (str), room_uuid (str), limit, offset

    Returns:
        str: JSON list of messages in that room.
    """
    try:
        data = await _request(
            "GET",
            f"/v1/channels/messages/{params.channel_unique_identifier}/chat/{params.room_uuid}/",
            params={"limit": params.limit, "offset": params.offset},
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class SendMessageInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    content: str = Field(..., description=f"Plain-text message content to send. {MENTION_HINT}")
    message_id: Optional[str] = Field(default=None, description="Optional client-supplied UUID for the message (for idempotency/de-duplication)")
    mentions: Optional[List[MentionInput]] = Field(default=None, description="Employees to mention in `content`. Put a `{{employee_id}}` placeholder in the content text for each mention; it will be substituted with the correct @[Name](id) syntax.")


@_tool(
    name="upservice_create_external_message",
    annotations={"title": "Create Upservice External Message", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_create_external_message(params: SendMessageInput) -> str:
    """Create a new external/inbound message (e.g. from an external channel integration).

    Args:
        params (SendMessageInput): content (str), message_id (optional UUID str), mentions (optional)

    Returns:
        str: JSON of the created message.
    """
    try:
        body = {"content": _apply_mentions(params.content, params.mentions), "message_id": params.message_id}
        data = await _request("POST", "/v1/channels/messages", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class SendChannelMessageInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    channel_unique_identifier: str = Field(..., description="The channel's unique identifier (UUID)")
    content: str = Field(..., description=f"Plain-text message content to send. {MENTION_HINT}")
    message_id: Optional[str] = Field(default=None, description="Optional client-supplied UUID for the message (for idempotency/de-duplication)")
    first_name: Optional[str] = Field(default=None, description="Sender first name, for channels that surface external sender identity")
    last_name: Optional[str] = Field(default=None, description="Sender last name")
    email: Optional[str] = Field(default=None, description="Sender email")
    phone: Optional[str] = Field(default=None, description="Sender phone")
    mentions: Optional[List[MentionInput]] = Field(default=None, description="Employees to mention in `content`. Put a `{{employee_id}}` placeholder in the content text for each mention; it will be substituted with the correct @[Name](id) syntax.")
    extra_fields: Optional[Dict[str, Any]] = Field(default=None, description="Additional raw fields (e.g. files) to merge into the request body")


@_tool(
    name="upservice_send_channel_message",
    annotations={"title": "Send Upservice Channel Message", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_send_channel_message(params: SendChannelMessageInput) -> str:
    """Create a new message directly in a channel (not tied to a specific chat room).

    Args:
        params (SendChannelMessageInput): channel_unique_identifier (str), content (str),
            message_id, first_name, last_name, email, phone, mentions (all optional), extra_fields (optional dict)

    Returns:
        str: JSON of the created message.
    """
    try:
        body = params.model_dump(exclude={"channel_unique_identifier", "extra_fields", "mentions"})
        if params.extra_fields:
            body.update(params.extra_fields)
        # Apply after extra_fields so a caller can't accidentally clobber the substituted
        # mention text by also passing a raw "content" in extra_fields.
        body["content"] = _apply_mentions(params.content, params.mentions)
        data = await _request("POST", f"/v1/channels/messages/{params.channel_unique_identifier}/", json_body=body)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class SendChatMessageInput(ToolInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    channel_id: str = Field(..., description="The channel unique identifier to send into")
    room_uuid: str = Field(..., description="The chat room UUID to send the message into")
    content: str = Field(..., description=f"Plain-text message content to send. {MENTION_HINT}")
    message_id: Optional[str] = Field(default=None, description="Optional client-supplied UUID for the message")
    mentions: Optional[List[MentionInput]] = Field(default=None, description="Employees to mention in `content`. Put a `{{employee_id}}` placeholder in the content text for each mention; it will be substituted with the correct @[Name](id) syntax.")


@_tool(
    name="upservice_send_chat_message",
    annotations={"title": "Send Upservice Chat Message", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_send_chat_message(params: SendChatMessageInput) -> str:
    """Send a message into a specific chat room within a channel.

    Args:
        params (SendChatMessageInput): channel_id (str), room_uuid (str), content (str), message_id (optional), mentions (optional)

    Returns:
        str: JSON of the sent message.
    """
    try:
        body = {"content": _apply_mentions(params.content, params.mentions), "message_id": params.message_id}
        data = await _request(
            "POST", f"/v1/channels/messages/{params.channel_id}/chat/{params.room_uuid}/", json_body=body
        )
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


DRIVE_FILE_PREFIX = "drive-"

_DRIVE_FILE_MESSAGE = (
    "Файл хранится в drive-сторадже, получение ссылки через этот метод не поддерживается "
    "— скачайте файл вручную через веб-интерфейс Upservice."
)


def _drive_file_guard(file_id: str) -> Optional[str]:
    """Return an explanatory message for drive-* file IDs, else None.

    The Upservice API answers 500 for these IDs, so we never issue the request.
    """
    if file_id.strip().lower().startswith(DRIVE_FILE_PREFIX):
        return _DRIVE_FILE_MESSAGE
    return None


class FileIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(
        ...,
        description=(
            "The Upservice file ID (from an attachment or upload). IDs starting with "
            "'drive-' are stored in the drive storage and have no download URL."
        ),
    )


@_tool(
    name="upservice_get_file_url",
    annotations={"title": "Get Upservice File Download URL", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_file_url(params: FileIdInput) -> str:
    """Get a fresh, time-limited download URL for a file/attachment.

    File IDs starting with 'drive-' are not supported by this endpoint (the API returns 500);
    such files must be downloaded manually from the Upservice web interface.

    Args:
        params (FileIdInput): file_id (str)

    Returns:
        str: JSON containing the file's download URL, or an explanatory message for drive-* IDs.
    """
    guard = _drive_file_guard(params.file_id)
    if guard:
        return guard
    try:
        data = await _request("GET", f"/v1/files/{params.file_id}/url")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UploadFileInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    file_path: str = Field(..., description="Absolute local filesystem path of the file to upload")


@_tool(
    name="upservice_upload_file",
    annotations={"title": "Upload Upservice File", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_upload_file(params: UploadFileInput) -> str:
    """Upload a local file to Upservice (e.g. to attach it to a task via its returned file ID).

    Args:
        params (UploadFileInput): file_path (absolute local path)

    Returns:
        str: JSON of the uploaded file record, including its ID.
    """
    try:
        data = await _upload_file("/v1/files/", params.file_path)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class UploadFileToChannelInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    channel_unique_identifier: str = Field(..., description="The channel's unique identifier (UUID)")
    file_path: str = Field(..., description="Absolute local filesystem path of the file to upload")


@_tool(
    name="upservice_upload_file_to_channel",
    annotations={"title": "Upload Upservice File To External Channel", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def upservice_upload_file_to_channel(params: UploadFileToChannelInput) -> str:
    """Upload a local file to an external channel in Upservice.

    Args:
        params (UploadFileToChannelInput): channel_unique_identifier (str), file_path (absolute local path)

    Returns:
        str: JSON of the uploaded file record, including its ID.
    """
    try:
        data = await _upload_file(f"/v1/files/{params.channel_unique_identifier}/", params.file_path)
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


class ChannelFileIdInput(ToolInput):
    model_config = ConfigDict(extra="forbid")
    channel_unique_identifier: str = Field(..., description="The channel's unique identifier (UUID)")
    file_id: str = Field(
        ...,
        description=(
            "The Upservice file ID (from an attachment or upload). IDs starting with "
            "'drive-' are stored in the drive storage and have no download URL."
        ),
    )


@_tool(
    name="upservice_get_channel_file_url",
    annotations={"title": "Get Upservice Channel File Download URL", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def upservice_get_channel_file_url(params: ChannelFileIdInput) -> str:
    """Get a fresh, time-limited download URL for a file/attachment scoped to an external channel.

    File IDs starting with 'drive-' are not supported by this endpoint (the API returns 500);
    such files must be downloaded manually from the Upservice web interface.

    Args:
        params (ChannelFileIdInput): channel_unique_identifier (str), file_id (str)

    Returns:
        str: JSON containing the file's download URL, or an explanatory message for drive-* IDs.
    """
    guard = _drive_file_guard(params.file_id)
    if guard:
        return guard
    try:
        data = await _request("GET", f"/v1/files/{params.channel_unique_identifier}/{params.file_id}/url")
        return _ok(data)
    except Exception as e:
        return _handle_api_error(e)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
