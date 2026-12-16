"""Async client for the EVENG REST API.

Reference: https://www.eve-ng.net/index.php/how-to-eve-ng-api/

EVENG speaks JSend: every response is a JSON object with a `status` field
("success", "fail", "error", "unauthorized", "forbidden") a `message`, and
an optional `data` payload. Authentication is cookie/session based -- you
POST credentials to `/api/auth/login` and reuse the returned session cookie
for every subsequent call.

Per EVE-NG's own documentation, "unauthorized" covers two distinct HTTP
codes with the same meaning: a bare 401 ("user should login") and 400
("user session has timed out") -- notably including a session invalidated
by the same account logging in elsewhere, since EVE-NG only allows one
active session per user ("If the same user login twice, the second login
disable the first one."). This client transparently relogins and retries
once whenever either HTTP status code comes back -- trusting the status
code itself, not the response body's own JSend `status` field, since a
session invalidated this way is confirmed live (server audit log,
timestamped) to come back as a bare 400 with a *generic* `"fail"` status
and EVE-NG's generic "Request not valid" message, not self-identifying
as an auth problem in the body at all.

This client owns a single `httpx.AsyncClient` (with cookie jar) per
instance, exposes an async context manager for lifecycle management, and
transparently (re)authenticates on first use.
"""

from __future__ import annotations

import asyncio
from types import TracebackType
from typing import Any
from urllib.parse import quote

import httpx

from .config import EvengSettings, get_eveng_settings
from .edition import is_pro_edition
from .exceptions import EvengAPIError, EvengAuthError, EvengError, EvengNotFoundError

JsonDict = dict[str, Any]


def _quote_path(path: str) -> str:
    """URL-encode a folder/lab path, preserving the '/' separators."""
    return quote(path, safe="/")


def _require(result: JsonDict | None, method: str, path: str) -> JsonDict:
    """Turn `_request`'s `None` -- a successful-looking HTTP status whose
    body didn't parse as JSON -- into an actual, readable error.

    Every `_get`/`_post`/`_put`/`_delete` caller used to do
    `assert result is not None` and trust `_request` never really
    returned `None` in practice. When it did, `str(AssertionError())` is
    a literal empty string: the tool call, and anything upstream of it
    (including the AI agent using this server), saw a blank error with
    no indication of what went wrong or which request caused it. This
    raises a proper `EvengAPIError` naming the method and path instead,
    right where the ambiguity actually arises, so every caller gets a
    real message for free rather than each needing its own check.
    """
    if result is None:
        raise EvengAPIError(
            f"EVE-NG returned an empty or unparseable response for {method} {path}, although the HTTP "
            "status looked successful. This can happen when the request follows another request to the "
            "same lab too quickly. Wait a few seconds, then retry the call."
        )
    return result


class EvengClient:
    """Thin async wrapper around the EVENG REST API."""

    def __init__(self, settings: EvengSettings | None = None, *, client: httpx.AsyncClient | None = None):
        self._settings = settings or get_eveng_settings()
        self._owns_client = client is None
        self._http = client or httpx.AsyncClient(
            base_url=self._settings.base_url,
            timeout=self._settings.timeout_seconds,
            verify=self._settings.verify_ssl,
        )
        self._authenticated = False
        # EVE-NG allows ONE active session per user: a second login kills the
        # first. So concurrent calls that all find the session expired must
        # share ONE relogin. `_session_gen` counts completed logins; a request
        # remembers the generation it was sent under, and after a 412/400/401
        # only logs in if nobody else already has since (see `_relogin`).
        self._login_lock = asyncio.Lock()
        self._session_gen = 0
        # Which single-node stop URL form this server accepts, learned lazily:
        # True = `/stop/stopmode=N` (PRO), False = plain `/stop` (Community),
        # None = not yet known. See `stop_node`.
        self._stop_uses_mode: bool | None = None

    # -- lifecycle -----------------------------------------------------

    async def __aenter__(self) -> EvengClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    # -- core request plumbing -----------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: JsonDict | None = None,
        params: JsonDict | None = None,
        auto_login: bool = True,
    ) -> JsonDict | None:
        sent_gen = self._session_gen
        response = await self._http.request(method, path, json=json, params=params)
        payload: JsonDict | None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        # EVE-NG's own documentation maps BOTH a bare HTTP 401 ("user
        # should login") AND HTTP 400 ("user session has timed out") to
        # "unauthorized" -- both mean the session is no longer valid,
        # (re)authenticate and retry once. Trust the HTTP status code
        # alone here, not the response body's own JSend `status` field:
        # confirmed live (server audit log, timestamped) that a session
        # invalidated by the same account logging in elsewhere -- EVE-NG
        # only allows one active session per user, "the second login
        # disables the first" -- comes back as a bare 400 with a
        # *generic* `"fail"` status and EVE-NG's generic "Request not
        # valid" message, not self-identifying as an auth problem in the
        # body at all, contradicting how the documentation describes it.
        # An earlier version of this check only matched a literal
        # `status == "unauthorized"` in the body and missed this case
        # entirely for exactly that reason.
        #
        # A THIRD, undocumented status code also means exactly this:
        # confirmed by reading EVE-NG's own PHP source
        # (includes/api_authentication.php, apiAuthorization()) that the
        # shared "is this cookie still valid?" check called by nearly
        # every authenticated endpoint returns HTTP 412 (not 400 or 401)
        # with `status: "unauthorized"` and message code 90001 when the
        # session is gone. EVE-NG's own published API docs don't mention
        # 412 at all -- only `/auth` (this client's `whoami`) is
        # special-cased in EVE-NG's source to return 401 instead
        # ("Set 401 not 412 for this page only -- used to refresh after a
        # logout"), which is why relying on 400/401 alone worked for
        # `whoami` but silently missed session/cookie loss on almost
        # every other endpoint: no relogin ever fired, so a repeated call
        # just kept hitting the same dead session and failing with 90001
        # again on every retry.
        #
        # Trade-off, accepted deliberately: this means EVERY 400/412 gets
        # one retry-with-relogin, including genuine validation failures
        # unrelated to auth (e.g. an invalid template name) -- for those,
        # the retry just reproduces the same error (relogging in doesn't
        # fix bad parameters), so the final error the caller sees is
        # identical, at the cost of one extra round-trip. That's a better
        # trade than silently missing real session invalidation, which
        # is confirmed to happen and previously had no reliable signal
        # to detect from the response body alone.
        needs_relogin = auto_login and response.status_code in (400, 401, 412)
        if (
            needs_relogin
            and response.status_code == 400
            and not (isinstance(payload, dict) and payload.get("status") == "unauthorized")
            and await self._session_is_alive()
        ):
            # An ambiguous bare 400 ("Request not valid (60027)" etc.) while
            # the session is demonstrably still valid is a genuine rejection
            # of THIS request, not an auth problem. Do not relogin: it cannot
            # help (the retry fails identically), costs a couple of seconds,
            # and -- since EVE-NG allows one session per user -- logs the same
            # account out of the web GUI or any other client.
            needs_relogin = False
        if needs_relogin:
            await self._relogin(sent_gen)
            return await self._request(method, path, json=json, params=params, auto_login=False)

        if payload is None:
            if response.status_code >= 500:
                raise EvengAPIError(
                    (
                        f"EVE-NG returned {response.status_code} {response.reason_phrase} for {method} {path} "
                        "with no JSON error body: an unhandled exception on the EVE-NG server, not a "
                        "problem with the request.\n\n"
                        "Most likely cause: a stale lab lock file left by an earlier failed request. "
                        "On the EVE-NG server, check for one with:\n"
                        "  find /opt/unetlab/labs/ -name '*.lock'\n"
                        "and remove any found with:\n"
                        "  find /opt/unetlab/labs/ -name '*.lock' -exec rm {} \\;\n"
                        "then retry the call. If it still fails, read the EVE-NG server's own logs "
                        "for the underlying exception."
                    ),
                    code=response.status_code,
                    status="server_error",
                )
            response.raise_for_status()
            return None

        status = payload.get("status")
        if status == "success":
            return payload
        if response.status_code == 404:
            raise EvengNotFoundError(payload.get("message", "Not found"))
        if status in {"unauthorized", "forbidden"}:
            raise EvengAuthError(payload.get("message", "Not authenticated"))
        raise EvengAPIError(
            payload.get("message", f"EVENG API error ({response.status_code})"),
            code=payload.get("code", response.status_code),
            status=status,
        )

    async def _get(self, path: str, **kw: Any) -> JsonDict:
        return _require(await self._request("GET", path, **kw), "GET", path)

    async def _post(self, path: str, json: JsonDict | None = None, **kw: Any) -> JsonDict:
        return _require(await self._request("POST", path, json=json, **kw), "POST", path)

    async def _put(self, path: str, json: JsonDict | None = None, **kw: Any) -> JsonDict:
        return _require(await self._request("PUT", path, json=json, **kw), "PUT", path)

    async def _delete(self, path: str, **kw: Any) -> JsonDict:
        return _require(await self._request("DELETE", path, **kw), "DELETE", path)

    # -- auth ------------------------------------------------------------

    async def login(self) -> JsonDict:
        payload = {
            "username": self._settings.username,
            "password": self._settings.password.get_secret_value(),
            "html5": self._settings.html5,
        }
        result = await self._request("POST", "/auth/login", json=payload, auto_login=False)
        if result is None:
            raise EvengAuthError("Login failed: empty response from EVENG")
        self._authenticated = True
        self._session_gen += 1
        return result

    async def _session_is_alive(self) -> bool:
        """True only if EVE-NG definitively says this session is still logged in.

        Uses `GET /auth` (whoami), which EVE-NG special-cases to return 401
        (not 412) when the session is gone. Anything other than a clean
        success -- 401, an auth error, a network problem, an odd body -- is
        reported as "not alive", which keeps the old behaviour (relogin).
        """
        try:
            result = await self._request("GET", "/auth", auto_login=False)
        except Exception:  # noqa: BLE001 -- unknown means "assume dead", the safe old behaviour
            return False
        return isinstance(result, dict) and result.get("status") == "success"

    async def _relogin(self, sent_gen: int) -> None:
        """Re-authenticate after a request failed as unauthenticated, once for all concurrent callers.

        `sent_gen` is the session generation the failed request was sent under.
        Callers are serialised; if another caller has already logged in since
        (the generation moved on), this one just reuses that fresh session
        instead of logging in again -- a second login would invalidate the
        first caller's brand-new session and make its retry fail with 90001.
        """
        async with self._login_lock:
            if self._session_gen != sent_gen:
                return
            self._authenticated = False
            await self.login()

    async def logout(self) -> JsonDict:
        # Deliberately calls `_request` directly, not `_get` -- `_get` now
        # raises via `_require` on an empty/unparseable body (see above),
        # but logout is the one confirmed case where EVE-NG returning
        # nothing back is a legitimate outcome, not an error.
        result = await self._request("GET", "/auth/logout", auto_login=False)
        self._authenticated = False
        return result or {"status": "success", "message": "Logged out"}

    async def whoami(self) -> JsonDict:
        return await self._get("/auth")

    async def ensure_authenticated(self) -> None:
        if self._authenticated:
            return
        sent_gen = self._session_gen
        async with self._login_lock:
            if not self._authenticated and self._session_gen == sent_gen:
                await self.login()

    # -- system ------------------------------------------------------------

    async def get_status(self) -> JsonDict:
        return await self._get("/status")

    async def list_node_templates(self) -> JsonDict:
        return await self._get("/list/templates/")

    async def get_node_template(self, template: str) -> JsonDict:
        return await self._get(f"/list/templates/{quote(template)}")

    async def list_network_types(self) -> JsonDict:
        return await self._get("/list/networks")

    async def list_user_roles(self) -> JsonDict:
        return await self._get("/list/roles")

    async def list_satellites(self) -> JsonDict:
        """EVE-NG PRO cluster members (the list behind a lab's Satellite dropdown).

        `GET /api/clusterfull`, confirmed from a live PRO 7.2.0-18 cluster's own
        GUI traffic. `data` maps an index to `{id, name, pubkey, online}`.
        """
        return await self._get("/clusterfull")

    # -- folders -----------------------------------------------------------

    async def list_folder(self, path: str = "/") -> JsonDict:
        return await self._get(f"/folders{_quote_path(path)}")

    async def add_folder(self, path: str, name: str) -> JsonDict:
        return await self._post("/folders", json={"path": path, "name": name})

    async def move_folder(self, path: str, new_path: str) -> JsonDict:
        return await self._put(f"/folders{_quote_path(path)}", json={"path": new_path})

    async def delete_folder(self, path: str) -> JsonDict:
        return await self._delete(f"/folders{_quote_path(path)}")

    async def list_all_labs(
        self,
        start_path: str = "/",
        *,
        max_depth: int = 25,
        max_folders: int = 500,
    ) -> list[JsonDict]:
        """Recursively list every lab reachable under `start_path`.

        EVE-NG's `GET /api/folders/{path}` endpoint (confirmed against the
        actual server source, api.php's `apiGetFolders()` route) only ever
        returns the immediate children of one folder -- there is no
        recursive/depth parameter. This walks the tree itself, one
        `list_folder` call per directory (breadth-first).

        Loop safety (the API always includes a ".." entry pointing back to
        the parent in every folder listing, and EVE-NG also exposes a
        virtual "/Running" folder that mirrors labs living elsewhere):
          - The ".." entry is always skipped, never followed as a child.
          - Each folder path is only ever queued/visited once (`visited`),
            even if it's referenced from more than one place.
          - `max_depth` (relative to `start_path`) and `max_folders` (total
            folders visited) are hard ceilings as a last line of defense
            against any future/unexpected API response shape.

        Labs are deduplicated by their `path` field, since EVE-NG's
        "/Running" view can otherwise list the same lab twice.
        """
        visited: set[str] = set()
        labs_by_path: dict[str, JsonDict] = {}
        queue: list[tuple[str, int]] = [(start_path, 0)]

        while queue:
            if len(visited) >= max_folders:
                break
            path, depth = queue.pop(0)
            if path in visited:
                continue
            visited.add(path)

            result = await self.list_folder(path)
            data = result.get("data") or {}

            for lab in data.get("labs", []) or []:
                lab_path = lab.get("path")
                if lab_path:
                    labs_by_path[lab_path] = lab

            if depth >= max_depth:
                continue
            for folder in data.get("folders", []) or []:
                name = folder.get("name")
                child_path = folder.get("path")
                if name == ".." or not child_path or child_path in visited:
                    continue
                queue.append((child_path, depth + 1))

        return sorted(labs_by_path.values(), key=lambda lab: lab.get("path", ""))

    async def list_all_folders(
        self,
        start_path: str = "/",
        *,
        max_depth: int = 25,
        max_folders: int = 500,
    ) -> list[JsonDict]:
        """Recursively list every folder reachable under `start_path`.

        Same approach and loop-safety guarantees as `list_all_labs` (see
        there for the detailed rationale): no recursive endpoint exists, so
        this walks the tree itself, breadth-first, always skipping the
        ".." entry every folder listing includes, never revisiting a folder
        path twice, and enforcing `max_depth`/`max_folders` ceilings.

        `start_path` itself is not included in the results (only folders
        found while walking beneath it), matching how `list_all_labs`
        doesn't include the folder it started from either.
        """
        visited: set[str] = set()
        folders_by_path: dict[str, JsonDict] = {}
        queue: list[tuple[str, int]] = [(start_path, 0)]

        while queue:
            if len(visited) >= max_folders:
                break
            path, depth = queue.pop(0)
            if path in visited:
                continue
            visited.add(path)

            result = await self.list_folder(path)
            data = result.get("data") or {}

            for folder in data.get("folders", []) or []:
                name = folder.get("name")
                child_path = folder.get("path")
                if name == ".." or not child_path or child_path in visited:
                    continue
                # Always record a discovered folder, even at the depth limit
                # -- only further recursion into it is what gets skipped.
                folders_by_path[child_path] = folder
                if depth < max_depth:
                    queue.append((child_path, depth + 1))

        return sorted(folders_by_path.values(), key=lambda f: f.get("path", ""))

    # -- users ---------------------------------------------------------------

    async def list_users(self) -> JsonDict:
        return await self._get("/users/")

    async def get_user(self, username: str) -> JsonDict:
        return await self._get(f"/users/{quote(username)}")

    async def add_user(
        self,
        username: str,
        password: str,
        *,
        name: str = "",
        email: str = "",
        role: str = "user",
        expiration: str = "-1",
        pod: int = 0,
        pexpiration: str = "-1",
    ) -> JsonDict:
        payload = {
            "username": username,
            "password": password,
            "name": name,
            "email": email,
            "role": role,
            "expiration": expiration,
            "pod": pod,
            "pexpiration": pexpiration,
        }
        return await self._post("/users", json=payload)

    async def edit_user(self, username: str, **fields: Any) -> JsonDict:
        return await self._put(f"/users/{quote(username)}", json=fields)

    async def delete_user(self, username: str) -> JsonDict:
        return await self._delete(f"/users/{quote(username)}")

    # -- labs -----------------------------------------------------------------

    async def get_lab(self, lab_path: str) -> JsonDict:
        return await self._get(f"/labs{_quote_path(lab_path)}")

    async def create_lab(
        self,
        path: str,
        name: str,
        *,
        version: str = "1",
        author: str = "",
        description: str = "",
        body: str = "",
        sat: str | None = None,
    ) -> JsonDict:
        payload: JsonDict = {
            "path": path,
            "name": name,
            "version": version,
            "author": author,
            "description": description,
            "body": body,
        }
        if sat is not None:
            payload["sat"] = sat
        return await self._post("/labs", json=payload)

    async def load_lab_context(self, lab_path: str, spy: int | str) -> JsonDict:
        """`GET /api/labs/<lab path>/<spy>` -- what EVE-NG PRO's web UI sends first
        when a lab is opened from "/Shared".

        Not in EVE-NG's public API docs; the request and its response
        ("User has been loaded (90002)", carrying `labuser`, `spy`,
        `lab`) were captured from the PRO web UI's network traffic. `spy`
        is the value the "/Shared" listing returns for that lab.
        """
        return await self._get(f"/labs{_quote_path(lab_path)}/{quote(str(spy), safe='')}")

    async def edit_lab(self, lab_path: str, **fields: Any) -> JsonDict:
        return await self._put(f"/labs{_quote_path(lab_path)}", json=fields)

    async def move_lab(self, lab_path: str, new_path: str) -> JsonDict:
        return await self._put(f"/labs{_quote_path(lab_path)}/move", json={"path": new_path})

    async def delete_lab(self, lab_path: str) -> JsonDict:
        return await self._delete(f"/labs{_quote_path(lab_path)}")

    async def get_lab_topology(self, lab_path: str) -> JsonDict:
        return await self._get(f"/labs{_quote_path(lab_path)}/topology")

    async def get_lab_links(self, lab_path: str) -> JsonDict:
        """All ethernet/serial endpoints available for connecting nodes."""
        return await self._get(f"/labs{_quote_path(lab_path)}/links")

    async def set_link_quality(self, lab_path: str, payload: dict[str, Any]) -> JsonDict:
        """PUT the full link-quality state (both endpoints) for one connection.

        PRO-only EVE-NG endpoint -- not in EVE-NG's own public API
        docs at all. See `tools/quality.py` for the confirmed request shape
        (captured live from a real PRO server's own GUI network traffic) and
        restrictions; this is just the raw PUT.
        """
        return await self._put(f"/labs{_quote_path(lab_path)}/quality", json=payload)

    # -- lab networks -----------------------------------------------------------

    async def list_lab_networks(self, lab_path: str, network_id: int | None = None) -> JsonDict:
        suffix = f"/{network_id}" if network_id is not None else ""
        return await self._get(f"/labs{_quote_path(lab_path)}/networks{suffix}")

    async def add_lab_network(
        self,
        lab_path: str,
        network_type: str,
        *,
        name: str | None = None,
        left: str = "0",
        top: str = "0",
        style: str = "Solid",
        icon: str = "01-Cloud-Default.svg",
        width: int = 0,
        linkstyle: str = "Straight",
        color: str = "",
        label: str = "",
        visibility: int = 1,
        hideme: int = 0,
        native_vlan: int = 1,
        smart: int = 0,
        pnet_out: str = "",
    ) -> JsonDict:
        """Create a network. Sends every field EVE-NG's own GUI sends when
        creating one, with matching defaults (confirmed live by comparing
        two networks created directly through the GUI, left behind
        specifically for this comparison, against what this project's own
        request was sending) -- not just `type`/`left`/`top`/`name`. Even
        after fixing the confirmed `left`/`top` omission bug, network
        creation was still silently failing to persist (reports success
        with an id, but never actually shows up), so rather than keep
        guessing at which single field matters, every field the GUI sends
        is sent here too. `count` and `id` are excluded: both are
        server-assigned/computed, not something a create request sets.

        `hideme` (0/1) is what actually controls whether a network renders
        as its own icon or as an invisible direct line -- NOT `visibility`
        (both of the GUI's own comparison networks had `visibility: 1`,
        differing only in `hideme`).

        Caveat (2026-10-05, Community server): a network created with
        `hideme=1` had no `hideme` attribute in the saved XML and still
        rendered visibly -- this server version appears to discard
        `style`, `width`, `linkstyle`, `color`, `label`, `hideme`,
        `native_vlan`, `smart` and `pnet_out` and to store only `type`,
        `name`, `left`, `top`, `visibility` and `icon`. They are still
        sent, matching the GUI's own request; other versions may keep them.
        """
        payload: JsonDict = {
            "type": network_type,
            "left": left,
            "top": top,
            "style": style,
            "icon": icon,
            "width": width,
            "linkstyle": linkstyle,
            "color": color,
            "label": label,
            "visibility": visibility,
            "hideme": hideme,
            "native_vlan": native_vlan,
            "smart": smart,
            "pnet_out": pnet_out,
        }
        if name is not None:
            payload["name"] = name
        return await self._post(f"/labs{_quote_path(lab_path)}/networks", json=payload)

    async def delete_lab_network(self, lab_path: str, network_id: int) -> JsonDict:
        return await self._delete(f"/labs{_quote_path(lab_path)}/networks/{network_id}")

    async def edit_lab_network(self, lab_path: str, network_id: int, **fields: Any) -> JsonDict:
        """PUT a partial update to an existing network. Only supplied fields are changed.

        Confirmed against a real, working reference implementation (a
        community EVE-NG SDK's `connect_node_to_node`): the way a
        node-to-node bridge actually ends up rendering as a direct line
        (not a separate network icon) is NOT a field set at creation time
        -- the bridge is created with `visibility=1` (visible), both
        interfaces are wired to it, and only then is `visibility` set to
        `0` via a separate PUT here. Setting it at creation time (what
        this project tried first, using `hideme`) doesn't produce the
        same result live -- confirmed by the user seeing no cable
        rendered at all, rather than a direct line.
        """
        return await self._put(f"/labs{_quote_path(lab_path)}/networks/{network_id}", json=fields)

    # -- lab nodes --------------------------------------------------------------

    async def list_lab_nodes(self, lab_path: str, node_id: int | None = None) -> JsonDict:
        suffix = f"/{node_id}" if node_id is not None else ""
        return await self._get(f"/labs{_quote_path(lab_path)}/nodes{suffix}")

    async def add_lab_node(
        self,
        lab_path: str,
        *,
        node_type: str,
        template: str,
        name: str | None = None,
        image: str | None = None,
        config: str = "Unconfigured",
        delay: int = 0,
        icon: str = "Router.png",
        left: str = "0",
        top: str = "0",
        ram: int | None = None,
        console: str = "telnet",
        cpu: int = 1,
        ethernet: int | None = None,
        extra: JsonDict | None = None,
    ) -> JsonDict:
        payload: JsonDict = {
            "type": node_type,
            "template": template,
            "config": config,
            "delay": delay,
            "icon": icon,
            "console": console,
            "cpu": cpu,
            # EVE-NG's own api_nodes.php (apiAddLabNode) reads $_POST['left']
            # unconditionally with no isset() check -- confirmed via a live
            # server's own error log: "Undefined array key 'left'" thrown as
            # a fatal ErrorException (PHP 8's undefined-array-key warning,
            # promoted to an exception by EVE-NG's error handler) whenever
            # this key is missing from the request body, producing a 500
            # with no JSON body. So "left"/"top" must ALWAYS be present in
            # the payload, unlike every other optional field here -- never
            # omit them even when the caller didn't specify a canvas
            # position.
            "left": left,
            "top": top,
        }
        for key, value in (
            ("name", name),
            ("image", image),
            ("ram", ram),
            ("ethernet", ethernet),
        ):
            if value is not None:
                payload[key] = value
        if extra:
            payload.update(extra)
        return await self._post(f"/labs{_quote_path(lab_path)}/nodes", json=payload)

    async def delete_lab_node(self, lab_path: str, node_id: int) -> JsonDict:
        return await self._delete(f"/labs{_quote_path(lab_path)}/nodes/{node_id}")

    async def edit_lab_node(self, lab_path: str, node_id: int, **fields: Any) -> JsonDict:
        """PUT a partial update to an existing node. Only supplied fields are changed.

        Same pattern as `edit_lab`. EVE-NG generally requires a node to be
        stopped before some fields (notably `name`) can be changed -- the
        tool layer (`tools/nodes.py`) enforces that, not this method, which
        just performs the raw PUT.
        """
        return await self._put(f"/labs{_quote_path(lab_path)}/nodes/{node_id}", json=fields)

    async def get_node_interfaces(self, lab_path: str, node_id: int) -> JsonDict:
        return await self._get(f"/labs{_quote_path(lab_path)}/nodes/{node_id}/interfaces")

    async def set_node_interface(self, lab_path: str, node_id: int, interface_index: int, network_id: int) -> JsonDict:
        """Wire one of a node's interfaces to a network.

        EVE-NG has no dedicated "connect two nodes" endpoint -- this is
        the actual primitive underneath every kind of connection, node-to-
        node included (see `tools/nodes.py`'s `connect_interface` for how
        a node-to-node connection is built from this: create a bridge
        network, then call this once per node against the same network id).
        Confirmed against EVE-NG's own API docs and cheat sheet: `PUT
        /nodes/{id}/interfaces` with a body of `{"<index>": "<network_id>"}`.
        """
        payload = {str(interface_index): str(network_id)}
        return await self._put(f"/labs{_quote_path(lab_path)}/nodes/{node_id}/interfaces", json=payload)

    async def _node_action(self, lab_path: str, action: str, node_id: int | None) -> JsonDict:
        suffix = f"/{node_id}/{action}" if node_id is not None else f"/{action}"
        return await self._get(f"/labs{_quote_path(lab_path)}/nodes{suffix}")

    async def start_node(self, lab_path: str, node_id: int | None = None) -> JsonDict:
        """Start a single node, or every node in the lab if `node_id` is None."""
        return await self._node_action(lab_path, "start", node_id)

    async def _stop_node_form(self, lab_path: str, node_id: int, *, with_mode: bool, stopmode: int) -> JsonDict:
        suffix = f"/stopmode={stopmode}" if with_mode else ""
        return await self._get(f"/labs{_quote_path(lab_path)}/nodes/{node_id}/stop{suffix}")

    async def _guess_stop_uses_mode(self) -> bool:
        """First guess at which stop URL form to try: `stopmode` on PRO, plain on Community."""
        try:
            data = (await self.get_status()).get("data")
            return isinstance(data, dict) and is_pro_edition(data)
        except Exception:  # noqa: BLE001 -- only a first guess; the fallback in stop_node corrects it
            return False

    async def stop_node(self, lab_path: str, node_id: int | None = None, stopmode: int | None = None) -> JsonDict:
        """Stop one node, or every node in the lab if `node_id` is None.

        EVE-NG PRO's single-node stop only accepts the form the web GUI itself
        sends, `GET .../nodes/{id}/stop/stopmode={N}`; the documented plain
        `.../stop` is refused with HTTP 400 "Request not valid (60027)" while
        `start` works on the same session (confirmed live on PRO 7.2.0-18, and
        reported on other PRO versions). Community accepts plain `/stop`.
        `stopmode`: 0 graceful shutdown (ACPI/OS), 1 hard power off,
        2 hibernate (PRO), 3 automatic -- the GUI's default "Stop".

        With `stopmode=None` (default) the right form is chosen automatically:
        `stopmode=3` on PRO, plain on Community. If that form is refused with
        the generic 400 the other one is tried once, and whichever works is
        remembered for the rest of this client's life. An explicit `stopmode`
        is always sent as given, with no fallback. `node_id=None` (stop all)
        uses the bulk endpoint unchanged.
        """
        if node_id is None:
            return await self._node_action(lab_path, "stop", None)
        if stopmode is not None:
            if stopmode not in (0, 1, 2, 3):
                raise ValueError("stopmode must be 0 (graceful), 1 (power off), 2 (hibernate) or 3 (automatic)")
            return await self._stop_node_form(lab_path, node_id, with_mode=True, stopmode=stopmode)

        first = self._stop_uses_mode if self._stop_uses_mode is not None else await self._guess_stop_uses_mode()
        try:
            result = await self._stop_node_form(lab_path, node_id, with_mode=first, stopmode=3)
        except EvengAPIError as exc:
            if not (exc.code in (400, 60027) or "60027" in str(exc)):
                raise
            try:
                result = await self._stop_node_form(lab_path, node_id, with_mode=not first, stopmode=3)
            except EvengError:
                raise exc from None  # report the preferred form's error; both forms were refused
            self._stop_uses_mode = not first
            return result
        self._stop_uses_mode = first
        return result

    async def wipe_node(self, lab_path: str, node_id: int | None = None) -> JsonDict:
        return await self._node_action(lab_path, "wipe", node_id)

    async def export_node(self, lab_path: str, node_id: int | None = None) -> JsonDict:
        return await self._node_action(lab_path, "export", node_id)

    # -- pictures -----------------------------------------------------------

    async def list_lab_pictures(self, lab_path: str, picture_id: int | None = None) -> JsonDict:
        suffix = f"/{picture_id}" if picture_id is not None else ""
        return await self._get(f"/labs{_quote_path(lab_path)}/pictures{suffix}")


__all__ = [
    "EvengClient",
    "EvengError",
    "EvengAuthError",
    "EvengNotFoundError",
    "EvengAPIError",
]
