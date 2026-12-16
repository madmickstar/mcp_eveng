"""Tools for labs another user has shared with you (EVE-NG PRO lab sharing).

A lab shared with you is *not* a normal lab, so it has its own tools rather
than being folded into `open_lab`:

- It is listed in the `/Shared` folder under a different name,
  `<lab name>.unl (<owner username>)`, and only for the users it was shared
  with -- every user sees their own, different list.
- Its real path is the owner's (`/Users/<owner>/<lab>.unl`), not a path
  under `/Shared`. That real path is what every other lab tool needs.
- The PRO web UI sends `GET /labs/<real path>/<spy>` ("User has been
  loaded") before it loads such a lab; `open_shared_lab` does the same.
  None of this is in EVE-NG's public API docs -- it comes from the web UI's
  own network traffic.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..client import EvengClient
from ..confirmation import format_numbered, resolve_selection
from ..edition import is_pro_edition
from ..exceptions import EvengError
from .labs import _OPEN_LAB_MENU, _is_locked

GetClient = Callable[[], Awaitable[EvengClient]]

_SHARED_FOLDER = "/Shared"
_UNL_BEFORE_OWNER = re.compile(r"\.unl(?=(?:\s*\([^()]*\))?\s*$)", re.IGNORECASE)
_OWNER_SUFFIX = re.compile(r"\(([^()]*)\)\s*$")

NAMING_HELP = (
    "A lab shared with you is named `<lab name> (<owner username>)`, exactly as it is listed under the "
    "/Shared folder in the EVE-NG web UI, e.g. `VXLAN EVPN (username.ai)`. The `.unl` extension is optional, "
    "and matching is case-insensitive. Call `list_shared_lab` to see the exact names available to you."
)

USAGE_HELP = (
    "Use the returned `lab_path` (the owner's real path) in every other lab tool "
    "(get_lab_topology, list_lab_nodes, add_lab_node, ...). Never use a /Shared/... path."
)


async def _require_pro(client: EvengClient) -> dict[str, Any] | None:
    """An error result when the server is Community edition, else None."""
    status = await client.get_status()
    status_data = status.get("data") if isinstance(status, dict) else None
    if is_pro_edition(status_data if isinstance(status_data, dict) else {}):
        return None
    return {
        "status": "error",
        "message": (
            "Lab sharing is a PRO-only EVE-NG feature. This server is running Community edition, "
            "so there are no shared labs here."
        ),
    }


def _display_name(lab: dict[str, Any]) -> str:
    """The lab's name as the web UI shows it: file name without `.unl`, owner suffix kept."""
    return _UNL_BEFORE_OWNER.sub("", str(lab.get("file", "")))


def _owner(lab: dict[str, Any]) -> str | None:
    match = _OWNER_SUFFIX.search(str(lab.get("file", "")))
    return match.group(1) if match else None


def _is_shared_with_me(lab: dict[str, Any]) -> bool:
    """A lab in the /Shared folder that was shared with you by another user.

    Excludes labs that merely sit inside /Shared itself (their path is
    `/Shared/...` and they carry no "(owner)" name).
    """
    path = str(lab.get("path", ""))
    in_shared_folder = path.startswith(_SHARED_FOLDER + "/")
    return not in_shared_folder or _owner(lab) is not None


async def _shared_labs(client: EvengClient) -> list[dict[str, Any]]:
    """Labs shared with the logged-in user: only labs, only directly in /Shared, only shared ones."""
    result = await client.list_folder(_SHARED_FOLDER)
    data = result.get("data") or {}
    labs = [lab for lab in data.get("labs", []) or [] if lab.get("path") and _is_shared_with_me(lab)]
    return sorted(labs, key=lambda lab: _display_name(lab).lower())


def _entry(lab: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": _display_name(lab),
        "owner": _owner(lab),
        "lab_path": lab.get("path"),
        "spy": lab.get("spy"),
        "modified": lab.get("mtime"),
        "locked": _is_locked(lab),
    }


def _names_block(labs: list[dict[str, Any]]) -> str:
    return format_numbered([_display_name(lab) for lab in labs]) if labs else "(none)"


async def list_shared_lab(client: EvengClient) -> dict[str, Any]:
    """List the labs other users have shared with you (PRO), and nothing else.

    Reads the `/Shared` folder but returns only the labs shared with the
    logged-in user: no folders, and no other labs. Each entry's `name` is
    the exact text to give `open_shared_lab`.
    """
    error = await _require_pro(client)
    if error:
        return error

    labs = await _shared_labs(client)
    if not labs:
        return {
            "status": "success",
            "message": "No labs are shared with you.",
            "data": {"labs": [], "count": 0},
        }
    return {
        "status": "success",
        "message": (
            f"{len(labs)} lab(s) shared with you:\n{_names_block(labs)}\n\n"
            f"{NAMING_HELP}\nOpen one with `open_shared_lab`. {USAGE_HELP}"
        ),
        "data": {"labs": [_entry(lab) for lab in labs], "count": len(labs)},
    }


def _matches_exact(lab: dict[str, Any], needle: str) -> bool:
    """Exact (case-insensitive) match on display name, file name, or path; `needle` is lowercase."""
    return needle in (
        _display_name(lab).strip().lower(),
        str(lab.get("file", "")).strip().lower(),
        str(lab.get("path", "")).strip().lower(),
    )


def _matches_partial(lab: dict[str, Any], needle: str) -> bool:
    return (
        needle in _display_name(lab).lower()
        or needle in str(lab.get("file", "")).lower()
        or needle in str(lab.get("path", "")).lower()
    )


async def open_shared_lab(client: EvengClient, name: str = "", selection: str = "") -> dict[str, Any]:
    """Open a lab shared with you (PRO): load its shared context, read it, report what's next.

    `name` must be the lab as listed by `list_shared_lab`:
    `<lab name> (<owner username>)`. Matching is case-insensitive and
    exact when possible, otherwise a substring. If several shared labs
    match, they are numbered and you re-call with `selection`.
    """
    error = await _require_pro(client)
    if error:
        return error

    labs = await _shared_labs(client)
    if not name or not name.strip():
        return {
            "status": "error",
            "message": f"Missing required argument `name`. {NAMING_HELP}\n\nShared with you:\n{_names_block(labs)}",
            "data": {"available": [_display_name(lab) for lab in labs]},
        }

    needle = name.strip().lower()
    exact = [lab for lab in labs if _matches_exact(lab, needle)]
    candidates = exact if len(exact) == 1 else [lab for lab in labs if _matches_partial(lab, needle)]

    if not candidates:
        return {
            "status": "error",
            "message": (
                f"No lab shared with you matches {name!r}. {NAMING_HELP}\n\nShared with you:\n{_names_block(labs)}"
            ),
            "data": {"available": [_display_name(lab) for lab in labs]},
        }

    if len(candidates) == 1:
        target = candidates[0]
    else:
        names = [_display_name(lab) for lab in candidates]
        if not selection.strip():
            return {
                "status": "selection_required",
                "message": (
                    f"{len(names)} shared labs match {name!r}:\n{format_numbered(names)}\n\n"
                    "Call `open_shared_lab` again with `selection` set to the number or the full name "
                    "`<lab name> (<owner username>)` of the one you want."
                ),
                "data": {"matches": names},
            }
        resolved, invalid = resolve_selection(selection, candidates, _matches_exact)
        if invalid or not resolved:
            return {
                "status": "error",
                "message": (
                    f"Could not match {selection!r} to any current shared lab. Matches:\n{format_numbered(names)}"
                ),
                "data": {"matches": names},
            }
        if len(resolved) > 1:
            return {
                "status": "error",
                "message": f"Only one lab can be opened at a time. Pick exactly one:\n{format_numbered(names)}",
                "data": {"matches": names},
            }
        target = resolved[0]

    lab_path = str(target["path"])
    spy = target.get("spy")
    owner = _owner(target)
    context_loaded = False
    warning = ""
    if spy is None or str(spy) in ("", "-1"):
        warning = (
            "\n\nWarning: the /Shared listing gave no `spy` value for this lab, so the shared context was not loaded."
        )
    else:
        try:
            await client.load_lab_context(lab_path, spy)
            context_loaded = True
        except EvengError as exc:
            warning = (
                f"\n\nWarning: loading the shared-lab context (GET /labs{lab_path}/{spy}) failed: {exc}. "
                "Continuing with a plain lab read; other lab tools may not work on this lab."
            )

    result = await client.get_lab(lab_path)
    data = result.get("data") or {}
    locked = _is_locked(data)
    lab_name = str(data.get("name") or _display_name(target))
    who = f" shared by {owner}" if owner else ""
    context = "Shared context loaded." if context_loaded else "Shared context NOT loaded."

    return {
        "status": "success",
        "message": (
            f"Shared lab {lab_name!r}{who} is {'locked' if locked else 'unlocked'}. {context}\n\n"
            f"{USAGE_HELP}{warning}\n\n{_OPEN_LAB_MENU}"
        ),
        "data": {
            **data,
            "lab_path": lab_path,
            "lab_name": lab_name,
            "lock": locked,
            "owner": owner,
            "spy": spy,
            "shared_context_loaded": context_loaded,
        },
    }


def register(mcp: FastMCP, get_client: GetClient, enabled: Callable[[str], bool]) -> None:
    if enabled("list_shared_lab"):

        @mcp.tool(name="list_shared_lab")
        async def _list_shared_lab() -> dict[str, Any]:
            """List the labs other users have shared with you (PRO only).

            Start here for any lab that someone else owns and shared with
            you -- NOT `list_labs`/`open_lab`, which are for your own labs.
            Returns only the labs shared with the logged-in user (every user
            sees a different list): no folders, no other labs. Each lab is
            named `<lab name> (<owner username>)`; use that exact name with
            `open_shared_lab`.
            """
            return await list_shared_lab(await get_client())

    if enabled("open_shared_lab"):

        @mcp.tool(name="open_shared_lab")
        async def _open_shared_lab(name: str = "", selection: str = "") -> dict[str, Any]:
            """Open a lab another user shared with you (PRO only), ready for editing.

            Workflow for shared labs: `list_shared_lab` -> `open_shared_lab`
            -> use the returned `lab_path` in every other lab tool
            (get_lab_topology, list_lab_nodes, add_lab_node, start_node,
            ...). The `lab_path` is the owner's real path, e.g.
            `/Users/<owner>/<lab>.unl` -- never a `/Shared/...` path. Do not
            use `open_lab` for these.

            The name must be `<lab name> (<owner username>)`, as listed by
            `list_shared_lab`, e.g. `VXLAN EVPN (username.ai)`; the `.unl`
            is optional and case is ignored. A wrong or missing name returns
            this naming rule plus the labs available to you. If several
            labs match, they are numbered; call again with `selection` set to
            the number or the full name. The result's `shared_context_loaded`
            says whether EVE-NG's shared-lab context was loaded (it should
            be true).

            Args:
                name: The shared lab, as `<lab name> (<owner username>)`. Required.
                selection: When several matched, the number or full name of the one to open.
            """
            return await open_shared_lab(await get_client(), name, selection)
