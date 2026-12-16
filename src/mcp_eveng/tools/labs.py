"""MCP tools for EVENG lab management."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..client import EvengClient
from ..confirmation import format_numbered, resolve_selection, run_delete_flow
from ..dependencies import lab_lock
from ..edition import is_pro_edition
from .system import satellite_entries

GetClient = Callable[[], Awaitable[EvengClient]]


# -- lab satellite (PRO clusters) ----------------------------------------------
#
# A lab carries a `sat` field naming the cluster member its nodes run on.
# EVE-NG PRO's own satellite list (observed live, 7.2.0-18) maps:
#   any = "-1", master = "0", satellite1 = "1", satellite2 = "2", ...
# `get_lab` returns it as e.g. `"sat": "1"`.

_SATELLITE_ANY = "-1"
_SATELLITE_MASTER = "0"


def _resolve_satellite(satellite: str | int | None) -> str | None:
    """Turn a satellite name or id into EVE-NG's id string, or None if unset.

    Accepts "any", "master", "satellite1" (also "satellite 1" / "sat1"),
    or a raw id (1, "1", -1). Raises ValueError for anything else.
    """
    if satellite is None:
        return None
    text = str(satellite).strip().lower()
    if not text:
        return None
    if text == "any":
        return _SATELLITE_ANY
    if text == "master":
        return _SATELLITE_MASTER
    for prefix in ("satellite", "sat"):
        if text.startswith(prefix):
            number = text[len(prefix) :].strip(" _-")
            if number.isdigit():
                return str(int(number))
    if text.lstrip("-").isdigit() and int(text) >= -1:
        return str(int(text))
    raise ValueError(
        f"Unknown satellite {satellite!r}: use 'any', 'master', 'satellite1', 'satellite2', ... "
        "(or the numeric id: -1 = any, 0 = master, 1 = satellite1, ...)."
    )


async def _resolve_satellite_live(client: EvengClient, satellite: str | int | None) -> tuple[str | None, str | None]:
    """Resolve `satellite` to an id, checking it against the cluster's live list.

    Returns `(id, warning)`; `(None, None)` when unset. Raises ValueError for an
    unknown name or one the cluster does not have, so nothing is sent for it.
    If the list cannot be fetched, falls back to the static name -> id mapping
    (the post-write check in `_verify_satellite` still catches a rejected value).
    """
    text = "" if satellite is None else str(satellite).strip()
    if not text:
        return None, None
    try:
        entries = satellite_entries(await client.list_satellites())
    except Exception:  # noqa: BLE001 -- the live list is an optional safeguard
        entries = None
    if not entries:
        return _resolve_satellite(text), None
    by_name = {e["name"].lower(): e for e in entries}
    entry = by_name.get(text.lower())
    if entry is None:
        sat = _resolve_satellite(text)
        entry = next((e for e in entries if e["id"] == sat), None)
        if entry is None:
            available = ", ".join(f"{e['name']} (id {e['id']})" for e in entries)
            raise ValueError(f"No satellite {satellite!r} on this cluster. Available: {available}.")
    warning = f"Satellite {entry['name']!r} is reported offline." if not entry["online"] else None
    return entry["id"], warning


def _join_warnings(result: dict[str, Any], *warnings: str | None) -> dict[str, Any]:
    parts = [w for w in (result.get("warning"), *warnings) if w]
    if parts:
        result["warning"] = " ".join(parts)
    return result


async def _verify_satellite(
    client: EvengClient, lab_path: str, expected: str, result: dict[str, Any]
) -> dict[str, Any]:
    """Re-read the lab and warn (never raise) if EVE-NG did not store the requested satellite."""
    try:
        data = (await client.get_lab(lab_path)).get("data") or {}
        actual = data.get("sat") if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001 -- verification is best-effort
        result["warning"] = f"Could not re-read the lab to confirm its satellite: {exc}"
        return result
    if str(actual) != expected:
        result["warning"] = (
            f"EVE-NG did not apply the satellite: asked for sat={expected!r} but the lab reports "
            f"sat={actual!r}. Check the lab's Satellite setting in the GUI."
        )
    return result


async def get_lab(client: EvengClient, lab_path: str) -> dict[str, Any]:
    """Get metadata for a lab."""
    return await client.get_lab(lab_path)


# -- sharing arguments shared by create_lab / edit_lab (PRO) --------------------
#
# `share_with` / `unshare_with` take usernames (list, or one comma-separated
# string). Each name is matched case-insensitively: an exact match proceeds with
# no prompt; a single partial match proceeds too; several partial matches (or
# none) never guess -- the sharing change is skipped and the result lists the
# matches so the caller can re-run with exact usernames. The lab itself is
# still created/edited either way.

_PROMPT_LIST_LIMIT = 20


def _as_terms(value: str | list[str] | None) -> list[str]:
    """Normalise a name argument (list or comma-separated string) to unique, non-empty terms."""
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else list(value)
    terms: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text.lower() not in {t.lower() for t in terms}:
            terms.append(text)
    return terms


def _match_names(pool: list[str], terms: list[str]) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Match each term against `pool`: returns `(resolved, ambiguous, missing)`.

    Exact (case-insensitive) match wins; otherwise a substring match must hit
    exactly one name. Several hits -> `ambiguous[term]`; none -> `missing`.
    """
    resolved: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    missing: list[str] = []
    for term in terms:
        low = term.lower()
        hits = [u for u in pool if u.lower() == low]
        if len(hits) != 1:
            hits = [u for u in pool if low in u.lower()]
        if len(hits) == 1:
            if hits[0] not in resolved:
                resolved.append(hits[0])
        elif hits:
            ambiguous[term] = hits
        else:
            missing.append(term)
    return resolved, ambiguous, missing


def _sharing_prompt(ambiguous: dict[str, list[str]], missing: dict[str, str], retry: str) -> str:
    lines = ["Sharing NOT changed -- these names need a decision:"]
    for term, hits in ambiguous.items():
        shown = hits[:_PROMPT_LIST_LIMIT]
        more = f" (+{len(hits) - len(shown)} more -- use a more specific name)" if len(hits) > len(shown) else ""
        lines.append(f"{term!r} matches {len(hits)} users:\n{format_numbered(shown)}{more}")
    for term, reason in missing.items():
        lines.append(f"{term!r}: {reason}")
    lines.append(f"Choose from the list and {retry} with the exact username(s). No reply = no sharing change.")
    return "\n".join(lines)


async def _plan_sharing(
    client: EvengClient,
    lab_path: str | None,
    share_with: str | list[str] | None,
    unshare_with: str | list[str] | None,
    retry: str,
) -> dict[str, Any] | None:
    """Work out a lab's new `shared` list, read-only. None when no sharing was asked for.

    Returns `{"error": msg}` (nothing should be sent), or
    `{"final", "added", "removed", "prompt"}`: `final` is the full list to
    write (None = leave sharing alone), `prompt` a selection message (or None).
    `lab_path=None` means a lab that doesn't exist yet (no current shares).
    """
    add_terms, remove_terms = _as_terms(share_with), _as_terms(unshare_with)
    if not add_terms and not remove_terms:
        return None
    status = await client.get_status()
    status_data = status.get("data") if isinstance(status, dict) else None
    if not is_pro_edition(status_data if isinstance(status_data, dict) else {}):
        return {"error": "Lab sharing is a PRO-only EVE-NG feature; this server is Community edition."}
    try:
        users = await _list_usernames(client)
        existing = [] if lab_path is None else await _current_shared_users(client, lab_path)
    except Exception as exc:  # noqa: BLE001 -- e.g. a non-admin account cannot list users
        return {"error": f"Could not read the user list / current shares ({exc})."}
    if not users:
        return {"error": "No users found on this server."}

    added, amb_add, miss_add = _match_names(users, add_terms)
    removed: list[str]
    amb_rm: dict[str, list[str]] = {}
    miss_rm: list[str] = []
    if [t.lower() for t in remove_terms] == ["all"]:
        removed = list(existing)
    else:
        removed, amb_rm, miss_rm = _match_names(existing, remove_terms)
    if set(added) & set(removed):
        return {"error": "The same user is in both share_with and unshare_with."}

    ambiguous = {**amb_add, **amb_rm}
    missing = {t: "no user matches this name." for t in miss_add}
    missing.update({t: "not currently shared with this lab." for t in miss_rm})
    if ambiguous or missing:
        return {"final": None, "added": [], "removed": [], "prompt": _sharing_prompt(ambiguous, missing, retry)}

    new = [u for u in added if u not in existing]
    gone = [u for u in removed if u in existing]
    final = sorted((set(existing) | set(new)) - set(gone)) if (new or gone) else None
    return {"final": final, "added": new, "removed": gone, "prompt": None}


def _sharing_summary(plan: dict[str, Any]) -> str:
    if plan["prompt"]:
        return plan["prompt"]
    parts = []
    if plan["added"]:
        parts.append(f"shared with {', '.join(plan['added'])}")
    if plan["removed"]:
        parts.append(f"unshared from {', '.join(plan['removed'])}")
    return ("Sharing: " + "; ".join(parts) + ".") if parts else "Sharing: no change needed."


async def _verify_shared(client: EvengClient, lab_path: str, expected: list[str], result: dict[str, Any]) -> None:
    """Re-read the lab and warn (never raise) if EVE-NG did not store the shared list."""
    try:
        actual = sorted(await _current_shared_users(client, lab_path))
    except Exception as exc:  # noqa: BLE001 -- verification is best-effort
        _join_warnings(result, f"Could not re-read the lab to confirm its sharing: {exc}")
        return
    if actual != sorted(expected):
        _join_warnings(
            result,
            f"EVE-NG did not apply the sharing change: expected shared={sorted(expected)}, "
            f"but the lab reports {actual}.",
        )


def _attach_sharing(result: dict[str, Any], plan: dict[str, Any]) -> None:
    summary = _sharing_summary(plan)
    result["sharing"] = {
        "added": plan["added"],
        "removed": plan["removed"],
        "selection_required": bool(plan["prompt"]),
    }
    base = result.get("message")
    result["message"] = f"{base} {summary}" if base else summary


async def create_lab(
    client: EvengClient,
    path: str,
    name: str,
    version: str = "1",
    author: str = "",
    description: str = "",
    body: str = "",
    satellite: str | int | None = None,
    share_with: str | list[str] | None = None,
) -> dict[str, Any]:
    """Create a new (empty) lab, optionally on a satellite and shared with users (PRO)."""
    try:
        sat, sat_warning = await _resolve_satellite_live(client, satellite)
    except ValueError as exc:
        return {"status": "error", "message": f"{exc} Nothing was created."}
    lab_path = f"{path.rstrip('/')}/{name}.unl"
    plan = await _plan_sharing(client, None, share_with, None, f'call edit_lab(lab_path="{lab_path}", share_with=...)')
    if plan and plan.get("error"):
        return {"status": "error", "message": f"{plan['error']} Nothing was created."}
    fields: dict[str, Any] = {"version": version, "author": author, "description": description, "body": body}
    if sat is not None:
        fields["sat"] = sat
    result = await client.create_lab(path, name, **fields)
    if result.get("status") != "success":
        return result
    if sat is not None:
        await _verify_satellite(client, lab_path, sat, result)
        _join_warnings(result, sat_warning)
    if plan:
        if plan["final"] is not None:
            await client.edit_lab(lab_path, shared=plan["final"])
            await _verify_shared(client, lab_path, plan["final"], result)
        _attach_sharing(result, plan)
    return result


async def edit_lab(
    client: EvengClient,
    lab_path: str,
    name: str | None = None,
    version: str | None = None,
    author: str | None = None,
    description: str | None = None,
    body: str | None = None,
    satellite: str | int | None = None,
    share_with: str | list[str] | None = None,
    unshare_with: str | list[str] | None = None,
) -> dict[str, Any]:
    """Edit an existing lab's metadata and (PRO) add/remove shared users. Only supplied fields change."""
    try:
        sat, sat_warning = await _resolve_satellite_live(client, satellite)
    except ValueError as exc:
        return {"status": "error", "message": f"{exc} Nothing was changed."}
    async with lab_lock(lab_path):
        plan = await _plan_sharing(
            client, lab_path, share_with, unshare_with, f'call edit_lab(lab_path="{lab_path}", ...)'
        )
        if plan and plan.get("error"):
            return {"status": "error", "message": f"{plan['error']} Nothing was changed."}
        fields = {
            k: v
            for k, v in {
                "name": name,
                "version": version,
                "author": author,
                "description": description,
                "body": body,
                "sat": sat,
            }.items()
            if v is not None
        }
        if plan and plan["final"] is not None:
            fields["shared"] = plan["final"]
        if plan and not fields:
            return {
                "status": "success" if not plan["prompt"] else "selection_required",
                "message": _sharing_summary(plan),
            }
        result = await client.edit_lab(lab_path, **fields)
        if result.get("status") != "success":
            return result
        if name is None:
            if sat is not None:
                await _verify_satellite(client, lab_path, sat, result)
                _join_warnings(result, sat_warning)
            if plan and plan["final"] is not None:
                await _verify_shared(client, lab_path, plan["final"], result)
        if plan:
            _attach_sharing(result, plan)
        return result


# -- share_lab: add users to a lab's `shared` list, via edit_lab ---------------

_SHARE_LIST_LIMIT = 20


async def _list_usernames(client: EvengClient) -> list[str]:
    """Every EVE-NG username, from list_users."""
    result = await client.list_users()
    data = result.get("data") or {}
    if isinstance(data, dict):
        return sorted(str(k) for k in data)
    if isinstance(data, list):
        return sorted(str(item["username"]) for item in data if isinstance(item, dict) and item.get("username"))
    return []


async def _current_shared_users(client: EvengClient, lab_path: str) -> list[str]:
    result = await client.get_lab(lab_path)
    data = result.get("data") or {}
    shared = data.get("shared") if isinstance(data, dict) else None
    return [str(u) for u in shared] if isinstance(shared, list) else []


async def share_lab(
    client: EvengClient,
    lab_path: str,
    search: str = "",
    selection: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Share a lab with one or more users, added to whoever it's already shared with.

    **PRO only.** Listed as a separate toggleable feature
    ("Shared Lab", "Shared Project") on EVE-NG's own official
    features-compare page, and confirmed live on Community: `get_lab`
    never returns a `shared` key at all, and attempting to actually add a
    share fails with "Lab has not been modified" -- the request is
    accepted but silently has no effect. Confirmed directly (a Community
    user, not the official docs): there's no per-lab sharing concept to
    toggle at all on Community -- all labs are shared by default. This
    checks the server's edition first (same signal
    `connect_interface`/`export_node` use) and returns a clear error
    immediately on Community, rather than walking through the
    search/select flow only to fail at the very end.

    `search` is a case-insensitive substring match against every EVE-NG
    username -- empty matches everyone. The literal word "all" is a
    shortcut that bypasses searching/selecting entirely and shares with
    every user that exists.

    Otherwise: no matches cancels; more than 20 matches doesn't list them
    (unwieldy) -- it asks for a more specific search instead; exactly one
    match proceeds directly, no prompt; more than one (up to 20) is shown
    numbered, with an "all" option at the end meaning every *matched*
    user (not necessarily every user on the server, unless the search
    matched everyone). Pick via `selection` -- number(s), exact
    username(s), or "all".

    Existing shares are preserved: this adds to whoever the lab is
    already shared with via `edit_lab`, never replaces the list. Final
    confirmation lists every user about to be newly added; reply "accept"
    or "yes" (`confirm`) to apply -- same wording as every delete tool.
    """
    status_result = await client.get_status()
    status_data = status_result.get("data") if isinstance(status_result, dict) else None
    if not is_pro_edition(status_data if isinstance(status_data, dict) else {}):
        return {
            "status": "error",
            "message": (
                "Lab sharing is a PRO-only EVE-NG feature. This server is running Community "
                "edition, so it isn't available here. Nothing was changed."
            ),
        }

    all_users = await _list_usernames(client)
    if not all_users:
        return {"status": "cancelled", "message": "No users found on this server."}

    if search.strip().lower() == "all":
        target_users = list(all_users)
    else:
        needle = search.strip().lower()
        matches = [u for u in all_users if needle in u.lower()]
        described = f"{search!r}" if search.strip() else "(no search given -- everyone)"

        if not matches:
            return {"status": "cancelled", "message": f"No user found matching {described}."}

        if len(matches) > _SHARE_LIST_LIMIT:
            return {
                "status": "error",
                "message": (
                    f"{len(matches)} users match {described} -- too many to list (over "
                    f"{_SHARE_LIST_LIMIT}). Provide a more specific search string to narrow it down."
                ),
            }

        if len(matches) == 1:
            target_users = matches
        elif selection.strip().lower() == "all":
            target_users = list(matches)
        elif selection.strip():
            candidates = [{"username": u} for u in matches]
            resolved, invalid = resolve_selection(selection, candidates, lambda c, n: c["username"].lower() == n)
            if invalid or not resolved:
                return {
                    "status": "error",
                    "message": (
                        f"Could not match {selection!r} to any current user. Current "
                        f"matches:\n{format_numbered(matches)}"
                    ),
                    "data": {"matches": matches},
                }
            target_users = [c["username"] for c in resolved]
        else:
            return {
                "status": "selection_required",
                "message": (
                    f"{len(matches)} user(s) match {described}:\n{format_numbered(matches)}\n"
                    f"{len(matches) + 1}. all\n\n"
                    "Reply with `selection` set to the number(s), exact username(s), or "
                    '"all" to share with every user listed above.'
                ),
                "data": {"matches": matches},
            }

    existing = await _current_shared_users(client, lab_path)
    new_users = sorted(u for u in target_users if u not in existing)

    if not new_users:
        return {
            "status": "cancelled",
            "message": "Every selected user already has this lab shared with them; nothing to change.",
        }

    if not confirm:
        plural = "s" if len(new_users) != 1 else ""
        return {
            "status": "confirmation_required",
            "message": (
                f"Lab will be shared with {len(new_users)} new user{plural}: "
                f"{', '.join(new_users)}.\n"
                f"(Already shared with: {', '.join(existing) if existing else 'nobody'}.)\n\n"
                "Reply 'accept' or 'yes' to proceed; anything else cancels."
            ),
            "data": {"matches": new_users},
        }

    merged = sorted(set(existing) | set(new_users))
    await client.edit_lab(lab_path, shared=merged)

    plural = "s" if len(new_users) != 1 else ""
    return {
        "status": "success",
        "message": f"Shared lab with {len(new_users)} new user{plural}: {', '.join(new_users)}.",
    }


async def move_lab(client: EvengClient, lab_path: str, new_path: str) -> dict[str, Any]:
    """Move a lab to a different folder."""
    return await client.move_lab(lab_path, new_path)


async def get_lab_topology(client: EvengClient, lab_path: str) -> dict[str, Any]:
    """Get the full node/network connection topology of a lab."""
    return await client.get_lab_topology(lab_path)


async def get_lab_links(client: EvengClient, lab_path: str) -> dict[str, Any]:
    """Get all ethernet/serial endpoints available in a lab."""
    return await client.get_lab_links(lab_path)


async def list_lab_pictures(client: EvengClient, lab_path: str, picture_id: int | None = None) -> dict[str, Any]:
    """List background pictures/annotations placed in a lab, or get one by id."""
    return await client.list_lab_pictures(lab_path, picture_id)


async def list_labs(client: EvengClient, path: str = "/", search: str = "") -> dict[str, Any]:
    """Recursively list every lab under `path` (default: the whole server).

    Always recursive, regardless of `path` -- listing a specific folder
    walks the tree starting there. EVE-NG's API has no recursive-listing
    endpoint, so this walks the folder tree itself (see
    `EvengClient.list_all_labs` for the loop-safety details: every folder's
    ".." entry is skipped, each folder is visited at most once even if
    referenced more than once, and hard max_depth/max_folders ceilings
    guard against runaway recursion).

    `search`, if given, is a case-insensitive substring match against
    each lab's path or file name -- the same matching convention (and the
    same `_lab_matches` helper) as `delete_lab`/`open_lab`. Empty (the
    default) matches every lab found, same as everywhere else in this
    project an empty search string means "no filter".
    """
    labs = await client.list_all_labs(path)
    if search.strip():
        labs = [lab for lab in labs if _lab_matches(lab, search)]
    scope = f" matching {search!r}" if search.strip() else ""
    return {
        "status": "success",
        "message": f"Found {len(labs)} lab(s) under {path!r}{scope} (recursive).",
        "data": {"labs": labs, "count": len(labs)},
    }


def _lab_matches(lab: dict[str, Any], target: str) -> bool:
    """Case-insensitive substring match of `target` against a lab's path OR file name."""
    needle = target.strip().lower()
    file_name = str(lab.get("file", "")).lower()
    path = str(lab.get("path", "")).lower()
    return needle in file_name or needle in path


def _is_locked(lab_data: dict[str, Any]) -> bool:
    """Parse a lab's `lock` field, which EVE-NG may return as an int or a string."""
    lock = lab_data.get("lock", 0)
    if isinstance(lock, bool):
        return lock
    return str(lock).strip() not in ("0", "", "false", "False", "None")


def _lab_matches_exact(lab: dict[str, Any], needle: str) -> bool:
    """Exact (not substring) case-insensitive match against a lab's file name OR full path."""
    file_name = str(lab.get("file", "")).strip().lower()
    path = str(lab.get("path", "")).strip().lower()
    return needle in (file_name, path)


_OPEN_LAB_MENU = (
    "What would you like to do to it?\n\n"
    "* Add nodes \u2014 `add_lab_node` (pick a template via `list_node_templates`)\n"
    "* Add networks \u2014 `add_lab_network` (bridge, NAT, etc.)\n"
    "* Edit metadata \u2014 `edit_lab` (name, description, author, version, notes, satellite)"
)


async def open_lab(client: EvengClient, name: str, search_path: str = "/", selection: str = "") -> dict[str, Any]:
    """Look up a lab by path or name substring, report its lock status, and suggest next steps.

    Matching is a case-insensitive substring match, against either the
    lab's full path or its bare file name -- the same as `delete_lab`. The
    tree under `search_path` (default: everything) is searched recursively
    first, since EVE-NG's API has no server-side search.

    If exactly one lab matches, its status and the next-step menu are
    reported directly. If more than one matches, every match is listed
    (numbered) and you're asked to call again with `selection` set to
    either the list number or the lab's full name/path (case-insensitive)
    to pick which one to open.

    This is for your own labs. A lab another user shared with you (PRO,
    listed under /Shared as "<lab> (<owner>)") needs `list_shared_lab` /
    `open_shared_lab` instead.

    This is read-only: there is no "open a lab for editing" session in
    EVE-NG's API the way there is in its web GUI -- every change (adding a
    node, adding a network, editing metadata) is just its own direct API
    call, no prior "open" step required. This tool exists to look a lab up
    by a loose name/path and report what's there before you make one of
    those calls.
    """
    if not name or not name.strip():
        return {
            "status": "error",
            "message": "Missing required argument `name`: give the lab name or path (or part of it) to look up.",
        }

    all_labs = await client.list_all_labs(search_path)
    candidates = [lab for lab in all_labs if _lab_matches(lab, name)]

    if not candidates:
        return {
            "status": "cancelled",
            "message": (
                f"No lab found matching {name!r} under {search_path!r}. "
                "If it is a lab another user shared with you (PRO), it is not opened with this tool: "
                "use `list_shared_lab` and `open_shared_lab` instead."
            ),
        }

    if len(candidates) == 1:
        target = candidates[0]
    else:
        paths = [str(lab.get("path", lab.get("file", "?"))) for lab in candidates]

        if not selection.strip():
            return {
                "status": "selection_required",
                "message": (
                    f"{len(paths)} labs match {name!r}:\n{format_numbered(paths)}\n\n"
                    "Reply with the number or full name of the one you want to open."
                ),
                "data": {"matches": paths},
            }

        resolved, invalid = resolve_selection(selection, candidates, _lab_matches_exact)
        if invalid or not resolved:
            return {
                "status": "error",
                "message": (
                    f"Could not match {selection!r} to any current lab. Current matches:\n{format_numbered(paths)}"
                ),
                "data": {"matches": paths},
            }
        if len(resolved) > 1:
            return {
                "status": "error",
                "message": (f"Only one lab can be opened at a time. Pick exactly one:\n{format_numbered(paths)}"),
                "data": {"matches": paths},
            }
        target = resolved[0]

    lab_path = str(target["path"])
    result = await client.get_lab(lab_path)
    data = result.get("data") or {}
    locked = _is_locked(data)
    lock_label = "locked" if locked else "unlocked"
    lab_name = str(data.get("name") or target.get("file") or lab_path)

    return {
        "status": "success",
        "message": f"Lab {lab_name!r} is {lock_label}.\n\n{_OPEN_LAB_MENU}",
        "data": {**data, "lab_path": lab_path, "lab_name": lab_name, "lock": locked},
    }


async def delete_lab(
    client: EvengClient,
    name: str,
    search_path: str = "/",
    selection: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Delete exactly one lab, matched by path OR name substring (case-insensitive).

    Search -> select -> confirm, no special MCP host capability required:
      1. Call with just `name` (and optionally `search_path`). Nothing is
         deleted -- if exactly one lab matches, the response says to call
         again with confirm=true; if more than one match, it lists them
         and asks you to reply with `selection` (a number or the exact
         path/name).
      2. If there were multiple matches, call again with `selection` set;
         the response reports back exactly the one resolved lab and asks
         you to call again with confirm=true.
      3. Call again with confirm=true to actually delete it.

    Matching is a case-insensitive substring match (the search text just
    needs to appear anywhere), against either the lab's full path or its
    bare file name. The tree under `search_path` (default: everything) is
    searched recursively first, since EVE-NG's API has no server-side search.

    There is deliberately no bulk-delete option here, ever: only one lab
    can be deleted per call -- if `selection` still resolves to more than
    one, the call is refused.
    """
    if not name or not name.strip():
        return {
            "status": "error",
            "message": (
                "Missing required argument `name`: give the lab name or path (or part of it) to delete. Nothing was "
                "deleted."
            ),
        }

    all_labs = await client.list_all_labs(search_path)
    candidates = [lab for lab in all_labs if _lab_matches(lab, name)]

    async def _perform_delete(lab: dict[str, Any]) -> str | None:
        await client.delete_lab(str(lab.get("path", "")))
        return None

    return await run_delete_flow(
        candidates,
        matches_exact=_lab_matches_exact,
        describe=lambda lab: str(lab.get("path", lab.get("file", "?"))),
        noun="lab",
        selection=selection,
        confirm=confirm,
        allow_multiple=False,
        perform_delete=_perform_delete,
    )


def register(mcp: FastMCP, get_client: GetClient, enabled: Callable[[str], bool]) -> None:
    if enabled("get_lab"):

        @mcp.tool(name="get_lab")
        async def _get_lab(lab_path: str) -> dict[str, Any]:
            """Get metadata for a lab.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file, e.g. "/User1/Lab 1.unl".
            """
            return await get_lab(await get_client(), lab_path)

    if enabled("open_lab"):

        @mcp.tool(name="open_lab")
        async def _open_lab(name: str = "", search_path: str = "/", selection: str = "") -> dict[str, Any]:
            """Look up a lab by path or name substring, report its lock status, and suggest next steps.

            For your own labs. A lab another user shared with you (PRO,
            shown under /Shared as "<lab> (<owner>)") is NOT opened with
            this tool: use `list_shared_lab` then `open_shared_lab`.

            Read-only -- there is no "open for editing" session in EVE-NG's
            API the way there is in its web GUI; every change (add a node, add
            a network, edit metadata) is its own direct call, no prior "open"
            needed. This just looks the lab up and reports what's there first.
            Searches recursively under `search_path`; matching is a
            case-insensitive substring against path or file name, same as
            `delete_lab`. If more than one lab matches, they're listed and you
            pick one by number or full name/path (case-insensitive) via
            `selection`.

            Args:
                name: Lab file name/path, or a fragment of one. Required.
                search_path: Folder to search from, default "/" (the whole server).
                selection: When multiple labs matched, the number or full
                    name/path of the one to open.
            """
            return await open_lab(await get_client(), name, search_path, selection)

    if enabled("create_lab"):

        @mcp.tool(name="create_lab")
        async def _create_lab(
            path: str,
            name: str,
            version: str = "1",
            author: str = "",
            description: str = "",
            body: str = "",
            satellite: str | int | None = None,
            share_with: str | list[str] | None = None,
        ) -> dict[str, Any]:
            """Create a new (empty) lab, optionally on a specific satellite and shared with users (PRO).

            Args:
                path: Destination folder, e.g. "/User1".
                name: Lab name (the ".unl" extension is added automatically).
                version: Free-form version string.
                author: Lab author.
                description: One-line description.
                body: Free-form lab notes/usage guide.
                satellite: EVE-NG PRO cluster member the lab runs on: "any",
                    "master", "satellite1", "satellite2", ... (or the numeric
                    id: -1 any, 0 master, 1 satellite1, ...). Checked against
                    the cluster's live list (see `list_satellites`): a
                    satellite the cluster doesn't have is refused and nothing
                    is created. Omit to let EVE-NG use its default ("any").
                    The result carries a `warning` if EVE-NG did not store
                    the requested value or the satellite is offline.
                share_with: PRO only. Username(s) to share the new lab with
                    (list, or one comma-separated string). Each name is matched
                    case-insensitively against the server's users: an exact
                    match proceeds with no prompt; several matches (or none)
                    return a numbered list in the result and sharing is left
                    unchanged -- the lab is still created; follow up with
                    `edit_lab(share_with=<exact username>)`. Refused on
                    Community (nothing is created).
            """
            return await create_lab(
                await get_client(),
                path,
                name,
                version=version,
                author=author,
                description=description,
                body=body,
                satellite=satellite,
                share_with=share_with,
            )

    if enabled("edit_lab"):

        @mcp.tool(name="edit_lab")
        async def _edit_lab(
            lab_path: str,
            name: str | None = None,
            version: str | None = None,
            author: str | None = None,
            description: str | None = None,
            body: str | None = None,
            satellite: str | int | None = None,
            share_with: str | list[str] | None = None,
            unshare_with: str | list[str] | None = None,
        ) -> dict[str, Any]:
            """Edit an existing lab's metadata and (PRO) add/remove shared users. Only supplied fields are changed.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
                name: New name, if changing.
                version: New version, if changing.
                author: New author, if changing.
                description: New description, if changing.
                body: New body/notes, if changing.
                satellite: New satellite (PRO clusters), if changing: "any",
                    "master", "satellite1", ... or the numeric id. Checked
                    against the cluster's live list (see `list_satellites`).
                    The result carries a `warning` if EVE-NG did not store it
                    or the satellite is offline.
                share_with: PRO only. Username(s) to ADD to the lab's shared
                    list (list, or one comma-separated string); existing
                    shares are kept. Exact (case-insensitive) match proceeds
                    with no prompt; several matches (or none) return a
                    numbered list and sharing is left unchanged -- re-call
                    with the exact username. Other fields are still applied.
                unshare_with: PRO only. Username(s) to REMOVE from the lab's
                    shared list, matched against who it is currently shared
                    with the same way. "all" removes every share.
            """
            return await edit_lab(
                await get_client(),
                lab_path,
                name=name,
                version=version,
                author=author,
                description=description,
                body=body,
                satellite=satellite,
                share_with=share_with,
                unshare_with=unshare_with,
            )

    if enabled("share_lab"):

        @mcp.tool(name="share_lab")
        async def _share_lab(
            lab_path: str,
            search: str = "",
            selection: str = "",
            confirm: bool = False,
        ) -> dict[str, Any]:
            """Share a lab with one or more users, added to whoever it's already shared with.

            **PRO only** -- listed as a separate toggleable
            feature on EVE-NG's own official comparison page, and
            confirmed live it doesn't actually work on Community despite
            appearing to accept the request -- there's no per-lab
            sharing concept there at all, since all labs are shared by
            default. Checks the server's edition first and returns a
            clear error immediately on Community.

            `search` is a case-insensitive substring match against every
            EVE-NG username -- empty matches everyone. The literal word
            "all" is a shortcut that bypasses searching/selecting
            entirely and shares with every user that exists.

            Otherwise: no matches cancels; more than 20 matches doesn't
            list them (unwieldy) -- asks for a more specific search
            instead; exactly one match proceeds directly, no prompt; more
            than one (up to 20) is shown numbered, with an "all" option
            at the end meaning every *matched* user, not necessarily
            every user on the server. Pick via `selection` -- number(s),
            exact username(s), or "all".

            Existing shares are preserved -- this adds to whoever the lab
            is already shared with, never replaces the list. Final
            confirmation lists every user about to be newly added; reply
            "accept" or "yes" (`confirm`) to apply -- same wording as
            every delete tool.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
                search: Username fragment to search for, case-insensitive.
                    Empty matches every user; "all" shares with everyone directly.
                selection: When multiple users matched, the number(s),
                    exact username(s), or "all" (every matched user).
                confirm: Set true on the final call to actually apply.
            """
            return await share_lab(await get_client(), lab_path, search=search, selection=selection, confirm=confirm)

    if enabled("move_lab"):

        @mcp.tool(name="move_lab")
        async def _move_lab(lab_path: str, new_path: str) -> dict[str, Any]:
            """Move a lab to a different folder.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
                new_path: Destination folder path.
            """
            return await move_lab(await get_client(), lab_path, new_path)

    if enabled("delete_lab"):

        @mcp.tool(name="delete_lab")
        async def _delete_lab(
            name: str = "", search_path: str = "/", selection: str = "", confirm: bool = False
        ) -> dict[str, Any]:
            """Delete exactly one lab, matched by path OR name substring (case-insensitive).

            Search -> select -> confirm flow (see module docs). Searches
            recursively under `search_path` (EVE-NG's API has no server-side
            search). Matching is a case-insensitive substring match against
            path or file name -- "test" matches "test.unl", "testing.unl", and
            "/User1/test.unl" alike. Only one lab can be deleted per call.

            Args:
                name: Lab file name/path, or a fragment of one, to delete, e.g.
                    "test", "test.unl", or "/User1/test.unl". Required.
                search_path: Folder to search from, default "/" (the whole server).
                selection: When multiple labs matched, the number or exact
                    path/name of the one to delete.
                confirm: Set true on the final call to actually delete.
            """
            return await delete_lab(await get_client(), name, search_path, selection, confirm)

    if enabled("get_lab_topology"):

        @mcp.tool(name="get_lab_topology")
        async def _get_lab_topology(lab_path: str) -> dict[str, Any]:
            """Get the full node/network connection topology of a lab.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
            """
            return await get_lab_topology(await get_client(), lab_path)

    if enabled("get_lab_links"):

        @mcp.tool(name="get_lab_links")
        async def _get_lab_links(lab_path: str) -> dict[str, Any]:
            """Get all ethernet/serial endpoints available in a lab (useful before wiring nodes).

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
            """
            return await get_lab_links(await get_client(), lab_path)

    if enabled("list_lab_pictures"):

        @mcp.tool(name="list_lab_pictures")
        async def _list_lab_pictures(lab_path: str, picture_id: int | None = None) -> dict[str, Any]:
            """List background pictures/annotations placed in a lab, or get one by id.

            Args:
                lab_path: REQUIRED on every call. Full path to the .unl lab file.
                picture_id: Specific picture id, or omit to list all.
            """
            return await list_lab_pictures(await get_client(), lab_path, picture_id)

    if enabled("list_labs"):

        @mcp.tool(name="list_labs")
        async def _list_labs(path: str = "/", search: str = "") -> dict[str, Any]:
            """Recursively list every lab under `path` (default: the whole server).

            Always recursive -- listing a specific folder walks the tree
            starting there, not just that one level. EVE-NG's API has no
            recursive-listing endpoint, so this walks every folder in the tree
            itself, with loop protection (skips every ".." entry, never
            revisits a folder, and hard max_depth/max_folders ceilings).

            Args:
                path: Folder to start from, default "/" (the whole server).
                search: Case-insensitive substring to match against each
                    lab's path or file name -- same matching convention as
                    delete_lab/open_lab. Empty (the default) matches every
                    lab found under `path`.
            """
            return await list_labs(await get_client(), path, search)
