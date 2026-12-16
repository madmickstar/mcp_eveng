# mcp-eveng tool reference

Detailed design notes, confirmed EVE-NG quirks, and the reasoning behind
each tool's behavior — moved out of the main README to keep that focused
on getting started. See the README's "Available tools" section for the
full tool list and a one-line description of each.

## Controlling which MCP tools are exposed

Every tool can be individually enabled or disabled, via a dedicated
dotenv-syntax config file — kept separate from the main `.env` so tool
visibility is easy to review and diff independently of connection
settings. Copy **`tools.env.pro.example`** (PRO edition) or
**`tools.env.comm.example`** (Community edition) to `tools.env` (or point
`MCP_TOOLS_CONFIG_PATH` at wherever you keep it) and set any tool to
`enabled` or `disabled`:

```
get_status=enabled
list_users=disabled
```

The two example files list exactly the same tools — full parity, nothing
omitted from either — and differ only in the *value* of two lines:
`export_node`/`share_lab` are `enabled` in the PRO file and `disabled` in
the Community one, since both are PRO-only features (see
"EVE-NG Pro vs Community MCP tools" in the README) with nothing useful to
do on Community.
Everything else, including the six user-management tools, is listed
identically in both files: confirmed via direct manual testing against a
real Community server (adding a second admin user; adding a folder and
moving a lab into it) that user management and folder/lab operations work
normally there — they're disabled by default on both editions for the
same general reason (not exposing user administration to an LLM by
default), not because Community can't support them. Nothing stops you
from enabling `export_node`/`share_lab` on Community anyway if you'd
rather see the tools' own clear edition-check error message than not see
them at all — they're edition-gated at call time regardless of which file
you start from.

Any tool not listed in the file defaults to enabled. Any value other than
`disabled` (case-insensitive) is treated as enabled, so a typo in the file
fails safe — the tool stays visible rather than silently disappearing.

**The six user-management tools (`list_users`, `get_user`, `add_user`,
`edit_user`, `delete_user`, `list_user_roles`) plus `delete_lab` are
disabled by default**, even with no `tools.env` file present at all —
EVE-NG user administration often isn't something you want exposed to an
LLM by default, and deleting an entire lab is a more severe,
harder-to-recover-from action than deleting one thing inside it (unlike
`delete_folder`/`delete_lab_node`/`delete_lab_network`, all still enabled
by default). Set any of them to `enabled` in `tools.env` to turn them
back on.

A disabled tool isn't just hidden with an error if called — it's never
registered with the MCP server at all, so it doesn't appear in the tool
list a connected client sees in the first place. Call `list_tools` (with
no arguments) at any time to get a single authoritative answer to "what's
actually available right now" — it reflects `tools.env` exactly, since it
just reports what actually got registered.

## Sessions and relogin

EVE-NG only allows **one active session per user account** — confirmed
against EVE-NG's own official documentation: "each user can login from a
single location only. If the same user login twice, the second login
disable the first one." If the account this server logs in as (via
`EVENG_USERNAME`/`EVENG_PASSWORD`) is the same account used elsewhere at
the same time — the EVE-NG GUI, a separate script, another instance of
this server — whichever logs in most recently silently invalidates every
other session, including this one.

This is confirmed to actually happen, not just a documented possibility —
traced via a timestamped EVE-NG server audit log (`api.txt`) showing a
`stop` request failing with `400` in the exact same second as a second
login to the same account. What that log also revealed: the invalidated
session did **not** come back self-identifying as an auth problem — no
`status: "unauthorized"` in the response body, just a bare `400` with a
generic `"fail"` status and EVE-NG's generic `"Request not valid"`
message, indistinguishable at the JSON level from any other validation
failure. An earlier version of this project's relogin check looked for
the documented `status: "unauthorized"` marker and missed this exact case
because of that gap between documented and observed behavior.

`EvengClient` retries once, transparently, after a `401`, a `412` or a `400`
that says `status: "unauthorized"`. A **bare** `400` (generic `"fail"`, e.g.
`"Request not valid (60027)."`) is ambiguous, so the client first asks EVE-NG
whether the session is still valid (`GET /auth`, which EVE-NG special-cases to
answer `401` when it is not):

- session gone (the invalidated-by-another-login case above) → one relogin and
  one retry;
- session still alive → the `400` is a genuine rejection of that request
  (an invalid template name, or a node action EVE-NG refuses). It is raised
  immediately with **no relogin**: logging in cannot fix it, costs a couple of
  seconds, and, because EVE-NG allows one session per user, would log the
  same account out of the web GUI and any other client;
- the probe itself fails or is unclear → the old behaviour (relogin + retry).

Concurrent calls that all find the session expired share **one** relogin
rather than each logging in (a second login would invalidate the first
caller's fresh session and its retry would fail with `90001`).

A **third**, undocumented status code means exactly the same thing:
confirmed by reading EVE-NG's own PHP source
(`includes/api_authentication.php`'s `apiAuthorization()`, the shared
"is this session cookie still valid?" check called by nearly every
authenticated endpoint) that an invalid/expired session comes back as
**HTTP 412** — not 400 or 401 — with `status: "unauthorized"` and
message code 90001. EVE-NG's own published API docs don't mention 412
at all. Only `/auth` (this client's `whoami`) is special-cased in EVE-NG's
source to return 401 instead of 412 ("Set 401 not 412 for this page
only -- used to refresh after a logout") — which is exactly why relying
on 400/401 alone worked for `whoami` but silently missed session/cookie
loss on every *other* endpoint (labs, nodes, networks, folders, users,
status, templates — all of it): no relogin ever fired, so a retry just
kept hitting the same dead session and failing with 90001 again, every
time. `412` is now included in the same relogin-and-retry check as
`400`/`401`.

If you're troubleshooting something similar, using a separate, dedicated
account for this server (rather than sharing your own login) rules this
class of issue out entirely.

†-marked tools are disabled by default — see "Controlling which tools are
exposed" in the main README.

## Concurrent tool calls against the same lab

An AI agent's habit of firing several tool calls at once is harmless for
read-only tools, but several mutating tools do a read-then-decide-then-write
sequence against EVE-NG with real `await` gaps in between:
`connect_interface` reads a node's interfaces before deciding which one is
free and writing to it; `edit_lab_node` checks whether a node is running,
maybe stops it, then edits it. Two concurrent calls against the SAME lab
used to be able to each read the same "before" state and then both act on
it — e.g. both pick the same free interface, or a concurrent `start_node`
undoes the "make sure it's stopped first" step `edit_lab_node` had just
done a moment earlier.

`connect_interface`, `add_lab_node`, `edit_lab_node`, `delete_lab_node`,
`change_node_delay`, `edit_lab_nodes_by_template`, `start_node`,
`stop_node`, `wipe_node`, `add_lab_network`, `edit_lab_network`,
`delete_lab_network`, and `edit_lab` are now serialized per lab: each call
acquires a lock keyed on `lab_path` for its entire sequence, not just one
HTTP request, so a concurrent call against the *same* lab genuinely queues
behind it rather than interleaving partway through. Calls against
*different* labs are completely unaffected and still run fully in
parallel — only same-lab contention is serialized. From the calling
agent's perspective, a parallel tool-call habit becomes slower-but-correct
instead of a race: nothing fails or needs to be told to retry, the second
call just waits its turn.

This doesn't replace the "already-connected interface" confirmation check
described above (a genuine two-conflicting-instructions case), and it
doesn't change anything about lab-level operations like `create_lab`,
`delete_lab`, `share_lab`, or `move_lab`, which aren't covered by this
lock.

### A burst of concurrent calls used to be able to crash *every* call in it

A separate, deeper issue than the per-lab race above: all tool calls share
one process-wide `EvengClient` (and the one HTTP connection/session it
holds to EVE-NG), created once and reused — not one per request. That
singleton needs to outlive every individual request or session for as
long as the server process itself is running.

It used to be closed too early instead. `create_server()` wired the
client's teardown into FastMCP's `lifespan=` parameter, which reads as
"runs once when the server shuts down" but is actually scoped by the
`mcp` SDK to run once per connection/session (`--sse`, stateful `--http`)
or once per individual HTTP request (stateless `--http`, this project's
default) — never once for the whole process. In practice: an agent
firing off several `add_lab_node`/`add_lab_network` calls at once would
have the *first* of them to finish immediately close the shared HTTP
client — and every other call still in flight would then fail, typically
with `Cannot send a request, as the client has been closed.`, or
occasionally with no message at all if it was cut off mid-read. This
looked exactly like the per-lab race above at a glance (a burst of
parallel calls, most of them failing) but had nothing to do with lab
locking — it happened across different labs too, and even for read-only
tools, since it's the shared client itself being pulled out from under
every in-flight request, not any one tool's own logic.

Fixed by dropping the `lifespan=` wiring entirely: the client is now
closed exactly once, in `run()`, only after the whole server process is
done serving requests — the one point that's actually scoped to the
entire process regardless of transport.

**`add_lab_node` resolves `template` by search, not by exact id.**
`template` is a case-insensitive substring match against every available
template's id, name, and (best-effort) vendor — e.g. `"cisco"`,
`"juniper"`, `"vios"`, or `"csr1000v"` all work, not just the exact
template id. Empty (the default) matches every template. However many
match, the behavior is consistent: no matches cancels; exactly one match
proceeds directly with no prompt; more than one match lists every match
(numbered, with vendor shown) and asks you to call again with `selection`
set to the number or exact id/name of the one you want — same
number-or-exact-name pattern as the delete tools. Only templates with an
image installed are ever considered, same as `list_node_templates`'
default.

Once the template is resolved, it auto-fills defaults from it. Rather
than requiring you to know a template's RAM, CPU, ethernet count, console
type, and icon ahead of time, it calls `get_node_template` and uses the
template's own defaults for anything you didn't specify — this works the
same way for every vendor's templates, not just specific ones, since it
reads whatever the template itself reports. `node_type` also defaults to
the template's own declared type if you don't pass one. If the template
has more than one image available and you didn't specify `image`, it
doesn't guess: it returns the list of images (`status:
"selection_required"`) and asks you to call again with the one you want.
With exactly one image (or one you already specified), it proceeds
directly with no prompt.

It also passes through **every other default the template reports** as-is
(e.g. QEMU-specific fields like `qemu_version`, `qemu_arch`, `qemu_nic`,
`qemu_options`), matching what EVE-NG's own "Add Node" UI dialog actually
submits, rather than omitting them and hoping the server fills in
something sensible. One subtlety worth knowing: some list-type template
options report an empty `value` with the real default only encoded in a
list label like `{"value": "", "list": {"": "tpl(e1000)"}}` (observed for
`qemu_nic`) — this is unwrapped correctly rather than sent as an empty
string.

**`left`/`top` (canvas position) are never omitted, even when you don't
specify one** — this is the confirmed root cause of a `500 Internal Server
Error` (no JSON body) that reproduced on *every* node-add attempt against
a live EVE-NG PRO server, regardless of lab, template, node type, or
payload completeness — tracked down via the server's own error log:
EVE-NG's `api_nodes.php` (`apiAddLabNode()`) reads `$_POST['left']`
unconditionally with no `isset()` check, so PHP's "undefined array key"
warning gets promoted to a fatal exception by EVE-NG's own error handler
whenever that key is missing from the request body.

Instead of a bare fallback, an omitted `left`/`top` triggers **canvas
auto-placement**: nodes are placed left to right, 5 per row, 100 units
apart, starting at `(100, 100)`; a new row starts 100 units below the
previous one, back at the left edge. Before using a grid slot, existing
nodes already in the lab are checked, and any slot within 50 units of an
existing node on *both* axes is skipped in favor of the next one — so
adding nodes one at a time (or across many separate calls) lays them out
sensibly instead of piling up on top of each other or on top of anything
already there. You can still override either `left` or `top` with an
exact position, which skips auto-placement (and the extra `list_lab_nodes`
call it would otherwise make) entirely.

**`left`/`top` accept an integer or a string** on `add_lab_node`,
`edit_lab_node`, `add_lab_network` and `edit_lab_network` (`100` and
`"100"` are equivalent). EVE-NG's API wants strings, so an integer is
converted before it's sent; strings (including percentages such as
`"35%"`) pass through untouched. Previously the schema declared `str` only
and an agent sending `100` got a pydantic validation error it often
retried unchanged. Booleans are rejected.

**`edit_lab_node(lab_path, node_id, ...)` edits an existing node by id**
(not a name search, unlike `delete_lab_node` — editing is inherently about
one specific node you already know the id of, e.g. from `list_lab_nodes`).
Covers every field EVE-NG's own "Edit Node" dialog exposes — not just the
original small set: `name`, `icon`, `image`, `ram`/`cpu`/`cpulimit`/
`ethernet`, `console`/`config`, canvas position, `delay`, the QEMU-specific
fields (`qemu_version`/`qemu_arch`/`qemu_nic`/`qemu_options`),
`disable_offload`, `sat`, `eth_format`/`eth_name`, and `rdp_user`/
`rdp_password` (for rdp/rdp-tls console nodes). Deliberately excludes
`uuid` — an identity field EVE-NG assigns itself, not something meant to
be user-edited. Only supplied fields are changed. EVE-NG requires a node
to be stopped to edit it, on **both** PRO and Community (unlike
`connect_interface`'s wiring, which PRO allows on running nodes) — this
checks the node's current `status` first and calls `stop_node`
automatically if needed before applying the edit, so you don't have to
stop it yourself first.

If `name` is being changed and another node already has that exact name
(case-insensitive), it does **not** rename it — EVE-NG allows duplicate
node names, but silently creating one seemed worth avoiding by default.
Instead it comes back with `status: "confirmation_required"`, naming the
conflicting node; call again with either a different `name`, or the same
`name` plus `confirm_duplicate_name=true` to use it anyway. This is also
the way to actually *fix* a duplicate-name collision (rather than just
working around it via numbered selection every time, which is all
`delete_lab_node` and friends can do when two nodes share a name).

**`change_node_delay(lab_path, ...)` changes a node's startup delay** (how
many seconds it waits before auto-starting), one node or in bulk.
`node_id` always means single-node mode regardless of `bulk` — sets that
one node's delay to `delay` (default `10`). Otherwise `bulk=true` is
required, in one of two forms:
- `names` given (a name, or list of names — case-insensitive substring
  against every node's name): every match gets an *incrementing* delay
  (`increment`, default `10`) — the first matched node gets `increment`
  seconds, the second `increment*2`, and so on, in the order the names
  were given (and, within one name's several matches, by node id). A node
  matching more than one given name is only assigned a delay once, not
  once per matching term.
- `names` omitted: lists every node in the lab with its *current* delay
  (`status: "selection_required"`) and asks for `order` — the list
  numbers, in the sequence you want increasing delays applied (e.g.
  `"3,1,2"`); a partial subset is fine, only the listed nodes are touched.

Every mode ends the same way — one more explicit confirmation summarizing
every affected node (old delay → new delay) and warning that each will be
stopped first (required regardless of PRO/Community, same as
`edit_lab_node`). Reply **"accept" or "yes"** (`confirm`) to apply — same
wording as every delete tool and `edit_lab_nodes_by_template`, kept
consistent rather than introducing "confirm" as a third phrase for the
same thing. This confirmation step applies to *every* mode, including
single-node — the request that prompted this tool only explicitly asked
for it on the bulk-with-no-names path, but since every mode stops nodes,
the same safety step applies uniformly rather than only some of the time.

**`edit_lab_nodes_by_template(lab_path, vendor=..., template=..., ...)`
bulk-edits interfaces/cpu/memory/icon/image across nodes of exactly one
template** — the multi-node counterpart to `edit_lab_node`'s single-node
scope (`name` stays single-node-only: a duplicate-name check inherently
needs one specific node in mind, not a group). Never targets more than
one template per call.

Search by `vendor` and/or `template` (case-insensitive substring, at
least one required, both AND'd together if given) against each *existing
node's* template id and best-effort vendor — not the global catalog
(`add_lab_node`'s template search). More than one template matching never
guesses: every match is listed (numbered, with vendor and node count) and
you're asked to narrow further — a more specific `vendor`/`template`, or
`template_selection` (number or exact template id) — repeat until exactly
one remains.

Once resolved, `node_selection` picks which of that template's nodes to
target — `"all"`, or number(s)/exact name(s) (space/comma separated).
Unlike template resolution, `"all"` *is* a valid shortcut at this stage.

Then `component` (`"interfaces"`, `"cpu"`, `"memory"`, `"icon"`, or
`"image"` — a few case-insensitive synonyms accepted, e.g.
`"ethernet"`/`"ram"`) and `value` say what to change it to. For
`component="icon"`, `value` isn't used — `icon_search` narrows EVE-NG's
icon catalog the same way template matches do, resolved further via
`icon_selection`. For `component="image"`, `value` also isn't used —
`image_search` narrows *this resolved template's own* valid images (not
a global catalog like icons — images are template-scoped, e.g. `c8000v`
has 4, `viosl2` has 1), resolved further via `image_selection`. This is
what makes it possible to update a shared image (or firmware version)
across every node using a given template in one call, rather than
editing each node individually.

Whatever isn't supplied is prompted for one piece at a time. Every stage
is stateless — each call re-derives everything fresh from what's
currently given, so a reply just needs the one new piece plus whatever
was already resolved, not a repeat of the whole request.

The final step always asks for one more explicit confirmation,
summarizing every affected node, the template, and the change, and warns
that every affected node will be stopped first (required regardless of
PRO/Community, same as `edit_lab_node`). Reply **"accept" or "yes"**
(`confirm`) to apply — the same wording used by every delete tool, kept
consistent rather than introducing a third phrase like "confirm" for the
same thing. Anything else cancels; nothing changes until that reply.

**`connect_interface(lab_path, node_id, ...)` wires nodes together.**
EVE-NG has **no dedicated "connect two nodes" API endpoint** — confirmed
against EVE-NG's own API documentation, a real community troubleshooting
thread, and a working third-party client library, all independently
pointing at the same underlying mechanism: the actual primitive is `PUT
/nodes/{id}/interfaces` with a body like `{"0": "7"}` (interface index →
network id), wiring **one** node's interface to a network.

What looks like a direct line between two node icons in EVE-NG's own GUI
is an ordinary bridge network wired to both nodes' interfaces — but
getting it to actually *render* that way turned out to matter more than
initially assumed. Confirmed live and against a working reference
implementation: it is **not** something set when the network is created.
The correct, working sequence is: create the bridge network (visible,
default settings), wire both nodes' interfaces to it, and only *then*
set the network's own `visibility` field to `0` via a separate follow-up
call. Setting a hide-related field at creation time (tried first here)
does not produce a direct line — it produces no visible cable at all.
`connect_interface` now follows the proven sequence exactly.

`connect_interface` takes exactly one target:
- **`target_node_id`** — connects directly to another node. Creates a new
  bridge network behind the scenes (named `p2p_<node>_<if>_<node>_<if>`,
  the same convention observed used for this in the wild), wires both
  nodes' interfaces to it, then sets its `visibility` to `0` — reproducing
  exactly what a working reference implementation does.
- **`network_id`** or **`network_name`** — connects to a network you
  already created yourself (e.g. via `add_lab_network`). This one *stays
  visible* on the canvas as its own icon, same as wiring a cloud/bridge
  manually. `network_name` does an exact case-insensitive match against
  the lab's current networks and errors if more than one shares that
  name; use `network_id` directly to disambiguate.

`interface`/`target_interface`: pass the name as a string (e.g.
`"Gi0/0"`), matched as a case-insensitive *substring* search against the
node's *available* (unconnected) ethernet interface names, or omit
entirely to match every available interface. There's no
auto-pick-the-first-available default — a specific interface always has
to be named or chosen; if the search (or an omitted `interface`) matches
more than one available interface, this returns `status:
"selection_required"` with a numbered list instead of guessing, and
`interface_selection`/`target_interface_selection` (the number from that
list, or the exact interface name) resolves it on the next call — same
search → select pattern used everywhere else in this project. With only
one available interface, no prompt is needed regardless — there's no
actual choice to make. Scoped to ethernet interfaces only: EVE-NG's
interfaces API returns ethernet and serial as separate lists with no
confirmed data here on whether the `PUT` endpoint's index space covers
serial too, so rather than guess, serial isn't supported by name/search
(an explicit numeric index is still passed straight through either way,
for anyone who knows the right value).

An actual `int` (not a numeric *string*) is also accepted and used
directly as a literal 0-based index, bypassing name matching entirely —
see the next paragraph for why a digit-only string is deliberately
*not* treated the same way.

**A digit-only string used to be silently treated as a literal index too
— reported live, from real tool-call logs showing an agent connecting the
wrong interface.** Real interface names are almost always a mix of
letters and digits (`Gi0/0`, `eth0`, `Serial0/0`...), and some AI agents
were dropping the letters when formatting the argument — sending `"0"`
instead of `"Gi0/0"`. Since a digit-only string used to resolve exactly
like a true `int` index, that typo silently connected whatever happened
to sit at that array position — possibly a completely different
interface, and (worse) potentially one already connected to something,
since the literal-index path bypasses the "available only" restriction
every other input gets. A digit-only string is no longer treated as an
index: it now goes through the same name-substring search as any other
text, so it either still resolves correctly (when the surviving digits
happen to be a unique substring) or fails safely with a
`selection_required` prompt listing the real names when it's ambiguous —
never a silent wrong connection. A true `int` keeps working exactly as
before; it's the one unambiguous, deliberate way to target a position
(including an already-connected one), precisely because nothing produces
that *type* by accident the way a model mangles a string.

**An explicit index can point at an interface that's already connected to
something — the search/omitted paths can't, by construction, since both
are scoped to available interfaces only.** Reported live: a smaller/
weaker model was observed connecting interfaces it hadn't been told to,
and sometimes leaving an interface disconnected entirely — traced to
exactly this gap. Rewiring an already-connected interface silently
disconnects it from whatever it was previously wired to, with no separate
undo, so this checks first: if an explicit index (source or target)
resolves to an interface with a non-zero `network_id`, it returns
`status: "confirmation_required"` naming the interface and what it's
currently connected to, rather than proceeding — call again with
`confirm=true` to rewire it anyway, or supply a different interface.
This check happens before anything else with side effects (before target
network resolution, before the edition check, before stopping any node),
same discipline as an interface-resolution error.

**EVE-NG PRO allows wiring interfaces on running nodes; Community requires
every node involved to be stopped first.** `connect_interface` checks the
server's edition automatically (via `get_status`'s version string, e.g.
`"6.5.0-27-PRO"`) and, on Community only, stops whichever node(s) are
running before wiring them — you don't have to stop them yourself first,
same automatic behavior as `edit_lab_node`. Everything that can be
validated without side effects (interface resolution, target network
resolution) happens *before* any node is touched, so a node is never
stopped as a side effect of a connection that was going to fail anyway
(e.g. the other node having no free interface) — only once the connection
is confirmed workable does the edition check and any stopping happen.
See the README's "PRO vs Community differences" for the other two tools
that also behave differently by edition (`export_node`, `share_lab`).

**`add_lab_network` sends every field EVE-NG's own GUI sends when creating
a network** — not just `type`/`left`/`top`/`name`. This took two rounds to
actually fix: first, `left`/`top` being always present (the same bug class
as `add_lab_node`'s, but far more confusing here — omitting them from
`add_lab_node` produces a clean `500`; omitting them from
`add_lab_network` doesn't error at all, EVE-NG reports `201 Created` with
a plausible network id, but the network never persists). That alone
turned out not to be sufficient — confirmed live, the network still
silently failed to persist even with `left`/`top` always sent. Comparing
two networks created directly through EVE-NG's own GUI (one visible, one
hidden, left behind specifically for this comparison) against what this
project's request was actually sending revealed the real gap: EVE-NG's
own creation request includes 10 more fields (`style`, `icon`, `width`,
`linkstyle`, `color`, `label`, `visibility`, `hideme`, `native_vlan`,
`smart`) that this project wasn't sending at all. `EvengClient.add_lab_network`
now sends all of them, with the GUI's own observed defaults.
`connect_interface`'s node-to-node mode still polls for the new network to
actually appear before wiring to it (`_wait_for_network_ready`), kept as a
defensive check for genuine propagation delay independent of this.

`hideme` (`0`/`1`) was believed to control whether a network shows its
own icon, and held up on an earlier server — but a Community server
retested on 2026-10-05 did **not** store it (see "Network edits" below),
so treat it as best-effort. It also can't be used to make a node-to-node
bridge render as a direct line, which was this project's original theory
and turned out to be wrong: confirmed live, it produced no visible cable
at all rather than a direct one. The field that actually does this is
`visibility`, and only when set via a separate call *after* the network
is created and wired — never at creation time. See `connect_interface`
above for the corrected, verified-working sequence.

If `network_type` isn't given, `add_lab_network` fetches the current list
of valid types (via `list_network_types`) and prompts for one instead of
guessing or erroring — reply with the exact name, or its number from that
list (resolved as a 1-based index into the freshly-refetched,
alphabetically-sorted list).

`"cloud"`/`"cloud0"` through `"cloud9"` (case-insensitive) are also
accepted, resolved to `"pnet0"` through `"pnet9"` — confirmed against
EVE-NG's own official documentation: what the GUI displays as
`Cloud0`–`Cloud9` is always just `pnetN` at the API level (`cloud`/
`cloudN` isn't a value `list_network_types` or the creation endpoint
itself ever accepts — confirmed live, `list_network_types` only ever
returns `pnetN` keys, never `cloud`). EVE-NG creates exactly 10 of these
during installation, a fixed architectural limit rather than something
that scales with server hardware — each `pnetN` maps to one physical or
virtual NIC on the host, so `"cloud10"` and beyond are deliberately *not*
recognized aliases; they fall through as literal (invalid) type strings.

**Type availability check (0.11.1).** Before creating anything,
`add_lab_network` compares the resolved type (case-insensitive) with the
server's live `list_network_types`. A type the server doesn't have — e.g.
`pnet1`/`cloud1` on a host that only has `pnet0` — returns an error listing
the available types and nothing is sent, because EVE-NG itself only replies
HTTP 400 `Cannot add network to the lab (20021)`. Several networks may share
one type (e.g. two clouds both on `pnet0`). If the list can't be read, the
check is skipped and EVE-NG decides.

**`edit_lab_network(lab_path, network_id, ...)`** is the partial-update
counterpart to `add_lab_network`, same pattern as `edit_lab`/`edit_lab_node`
— only supplied fields are changed. This is what `connect_interface` uses
internally to set `visibility=0` after wiring a node-to-node bridge; call
it directly for anything else you want to change on an existing network.

**Network edits — what EVE-NG actually saves, and the lock-strand
workaround (confirmed live 2026-10-05 against a Community server, by
comparing tool calls with the raw `<network>` XML on the EVE-NG host).**
Only `name`, `left`, `top`, `visibility` and `icon` are stored. `style`,
`color`, `label` and `hideme` (and, on create, `width`, `linkstyle`,
`native_vlan`, `smart`, `pnet_out`) are accepted by the API but silently
discarded — the tools still send them (other EVE-NG versions may keep
them), but a "success" response does not mean they took effect; re-read
with `list_lab_networks` to check.

Worse, a PUT whose payload contains **only** `icon`/`style`/`color`/
`label`/`hideme` flips none of EVE-NG's internal "modified" flags and ends
in an unhandled server path: HTTP 500 with no JSON body, **and EVE-NG's
server-side lab lock file is never released**, so every later write to
that lab fails until `find /opt/unetlab/labs/ -name '*.lock' -exec rm {} \;`
is run on the EVE-NG host. `edit_lab_network` now avoids this the same way
`edit_lab_node` pads (see "Node edits" below): such a payload is padded with the
network's own current `name` (a value-blind field that always counts as a
change). If the network id doesn't exist, nothing is sent at all.

`add_lab_network` and `edit_lab_network` both take `icon`. Valid network
icon names are the `icons` list in `list_network_types`'s response — a
different catalogue from node icons (icons seen on nodes, such as
`Router-2D-Cat-Green-S.svg`, are not necessarily valid for networks).

**Node edits — confirmed live on EVE-NG 6.2.0-4 (2026-10-06).**
- *Only `name`, `left` and `top` flip EVE-NG's "modified" flag.* A node edit
  holding none of them (bare `icon`, `ram`, `config`, `delay`,
  `eth_name`, …) is rejected with `Cannot edit node … (20026)`. An earlier
  version assumed `icon`/`config`/`image` also flipped it and padded only
  `delay`-only edits. `edit_lab_node` and `edit_lab_nodes_by_template` now
  pad every such edit with the node's own current `name` (value-blind; not
  reported as a changed field; skipped if the current name is unknown rather
  than blanking it).
- *`image` cannot be changed.* Any node edit containing `image` returns HTTP
  500 and strands the lab lock, even when padded. `edit_lab_node` refuses
  before sending (naming the node, without stopping it), and
  `edit_lab_nodes_by_template` refuses `component="image"` up front. To use a
  different image, delete the node and re-add it with
  `add_lab_node(image=...)`; a fresh node with a valid image works.
- *`eth_name` / `eth_format` are accepted but not applied*: the edit reports
  success, but `get_node_interfaces` keeps the template names. The success
  message now says so.

**`visibility=0` on an unwired network deletes it.** Confirmed live: if a
network has nothing attached (`count` 0), setting `visibility=0` makes
EVE-NG remove it during the save while still reporting success (name
padding doesn't help; `visibility=1` is safe; a network with at least one
attached endpoint hides correctly). `edit_lab_network` therefore refuses
`visibility=0` unless the network's `count` is at least 1, and sends
nothing. To hide a bridge, wire something to it first.
`connect_interface` already does it in that order.

Not done: automatically releasing a stranded lock through the API. The
stranded lock is a `.lock` file on the EVE-NG host; `get_lab`'s `lock`
field (the lab file's GUI-editing attribute) read `0` during every
observed strand, so it is a different thing, and no EVE-NG API endpoint
that releases the file lock has been confirmed.

**`stop_node` and `stopmode` (EVE-NG PRO).** PRO refuses the documented
single-node `GET .../nodes/{id}/stop` with HTTP 400 `"Request not valid
(60027)."`; it only accepts the form the web UI sends,
`.../nodes/{id}/stop/stopmode={N}`. The client picks the right form for the
server's edition automatically (`stopmode=3` on PRO, plain on Community),
tries the other once if refused, and remembers what worked. `stopmode`
values, as in the UI's Stop menu: `0` graceful shutdown (ACPI/OS, only for
guests that support it), `1` hard power off, `2` hibernate (PRO), `3`
automatic (the default "Stop"). `stop_node` accepts `stopmode` as one of
`graceful`, `poweroff`, `hibernate`, `auto` or `0`-`3`.

**`start_node`/`stop_node`, when `node_id` is omitted (every node in the
lab), loop through each node individually rather than using EVE-NG's bulk
"all nodes" endpoint.** Confirmed live on a PRO server: the bulk endpoint
is unreliable — a bulk `stop_node()` call returned a genuine `500
Internal Server Error`, and a bulk `start_node()` call reported success
while one node silently never actually started. This isn't specific to
this server or this project's request format: a working reference
implementation (`evengsdk`) independently confirms it, deliberately
avoiding the bulk endpoint on PRO edition and looping per-node instead —
only Community edition uses the bulk endpoint there, per that library's
own source. Looping individually uses the exact same per-node calls
already confirmed working correctly elsewhere in this project. Failures
are aggregated rather than stopping at the first one, so one bad node
doesn't block every other node from being attempted — the result reports
exactly which nodes succeeded and which failed, with each failure's error
message, rather than a single pass/fail for the whole batch. Each node
started this way still respects its own configured `delay` (see
`change_node_delay`) — EVE-NG's staggered-boot behavior isn't tied to
using the bulk endpoint specifically.

**`telnet_node(lab_path, node_id, commands, ...)` is a fundamentally
different kind of tool from everything else in this project.** Every
other tool wraps EVE-NG's own REST API to manage lab-topology metadata
(nodes, networks, wiring, canvas layout). This one doesn't touch that API
at all — it opens a raw TCP connection directly to the host:port EVE-NG
itself reports for a running node's console (`list_lab_nodes`' own `url`
field), the same thing a real telnet client — or EVE-NG's own web console
button — connects to, and sends it live CLI commands. There is no REST
endpoint for "configure a running device's CLI"; the console connection
*is* the only way, in EVE-NG or on real hardware.

The node must already be running (`start_node` first) and use a telnet
console — most node types do; Docker/GUI nodes use rdp/vnc instead and
aren't supported here. Commands are sent one at a time, each only after
the previous one's output has settled (no new data for `wait_seconds`,
default 2s) — sending them all at once would race ahead of prompt changes
(entering config mode, for instance, changes what the device is ready to
accept next). Returns the full session transcript, not just success/
failure, since the actual device output is usually the point.

Implemented from scratch on raw `asyncio` sockets rather than `telnetlib`
— that module was deprecated in Python 3.11 and removed in 3.13, so
building new code on it would be a dead end. `src/mcp_eveng/telnet.py`
handles just enough of RFC 854 to work with EVE-NG's emulated consoles:
IAC (Interpret As Command) option negotiation is handled by refusing
every option offered (`WONT` to `WILL`, `DONT` to `DO`), which keeps the
session as plain text — what capturing scripted command/response output
needs, not a fully negotiated interactive terminal.

This sends whatever `commands` says verbatim to a live device — the same
judgment that applies to any console access applies here; there's no
vendor-aware command-safety filtering (building one would mean parsing
every possible CLI's syntax, which isn't attempted). Given that this is a
materially different risk profile from every other tool here, `telnet_node`
is a candidate worth disabling explicitly if you'd rather it be opt-in —
it's enabled by default like everything else in this project, but see
"Controlling which tools are exposed" in the main README for how to turn
it off in `tools.env`.

**`share_lab(lab_path, ...)` adds users to a lab's `shared` list**, via
`edit_lab` — the field `get_lab` already returns (`"shared": []`), just
not previously exposed as its own tool. `search` is a case-insensitive
substring against every EVE-NG username; empty matches everyone, and the
literal word `"all"` bypasses searching/selecting entirely to share with
every user that exists. Otherwise: no matches cancels; more than 20
matches doesn't dump an unwieldy list — it asks for a more specific
search instead; exactly one match proceeds directly, no prompt; more
than one (up to 20) is shown numbered, with an `"all"` option at the end
meaning every *matched* user, not necessarily everyone on the server.
Existing shares are always preserved — this reads the current `shared`
list first and adds to it, never replaces it, so sharing with one more
person doesn't silently revoke everyone else's access. Final
confirmation lists every user about to be newly added; reply **"accept"
or "yes"** (`confirm`) — same wording as every delete tool, kept
consistent.

**`create_lab` / `edit_lab` can share too (PRO, 0.11.0).** `share_with`
(both tools) and `unshare_with` (`edit_lab`) take usernames — a list or one
comma-separated string. Each name is matched case-insensitively: an exact
match proceeds with no prompt; several matches (or none) never guess —
sharing is left unchanged, the lab is still created/edited, and the result
lists the numbered matches so the agent can re-call with the exact username
(no reply = no sharing change). `unshare_with` matches against the lab's
*current* shares; `"all"` clears them. Existing shares are kept unless
explicitly removed, and on Community the request is refused before anything
is created. `share_lab` remains for the interactive search/confirm flow.

**`open_lab` vs `edit_lab`**: `open_lab(name)` is read-only — it looks a
lab up by a loose path/name fragment (same substring matching as
`delete_lab`), reports whether it's locked (by name, e.g. `"Lab
'my_killer_lab' is unlocked."`), and suggests next steps. If more
than one lab matches, they're all listed (numbered) and you pick one via
`selection` — either the list number or the lab's full name/path
(case-insensitive). There is no "open a lab for editing" session in
EVE-NG's API the way there is in its web GUI — every change is its own
direct call, no prior "open" step required. `edit_lab(lab_path, ...)` is
the tool that actually changes a lab's metadata (name, description,
author, version, notes) and needs an exact `lab_path`, not a search string.

**Labs shared with you (PRO): `list_shared_lab` and `open_shared_lab`.** A
lab another user shared with you is not a normal lab, so it has its own tools
and `open_lab` is not used for it. It is listed under `/Shared` as
`<lab name>.unl (<owner username>)` (each user sees only the labs shared with
them), but its real path is the owner's (`/Users/<owner>/<lab>.unl`). The web
UI sends `GET /labs/<real path>/<spy>` before loading it, and so does
`open_shared_lab`. This is not in EVE-NG's public API docs; it comes from the
web UI's network traffic.

Workflow: `list_shared_lab` → `open_shared_lab(name)` → pass the returned
`lab_path` to every other lab tool. Never use a `/Shared/...` path.

- `list_shared_lab()` returns only labs shared with you (no folders, no other
  labs): `name` (`<lab name> (<owner username>)`), `owner`, `lab_path`, `spy`,
  `modified`, `locked`.
- `open_shared_lab(name, selection="")` — `name` is
  `<lab name> (<owner username>)`, e.g. `VXLAN EVPN (username.ai)`; `.unl` is
  optional and case is ignored. An exact name wins, otherwise a substring is
  used. A missing or unknown name returns the naming rule plus the available
  labs. If several match, they are numbered and you re-call with `selection`
  (number or full name). The result has `lab_path`, `owner`, `spy`, `lock` and
  `shared_context_loaded` (should be `true`; if the context request fails the
  lab is still read, `false` is reported and a warning is added).
- Both are PRO-only: they refuse on Community and are `disabled` in
  `tools.env.comm.example`.

**`list_node_templates` only shows templates with an image installed, by
default.** EVE-NG's built-in catalog has ~180 templates, but most servers
only have images uploaded for a handful of them — the rest can't actually
be used to add a node yet. EVE-NG marks a template with no image by
suffixing its description — `.hided` on PRO, `.missing` on Community
(confirmed against live servers of both editions), and `has_image`
(returned by both `list_node_templates` and `get_node_template`, computed
the same way in both so they always agree on the same template) reflects
whichever suffix convention the server actually uses. `list_node_templates`
filters those out unless you pass `include_without_images=true`, in which
case you see the full catalog (each result's `has_image` field tells you
which is which).

**Vendor context on templates and nodes.** EVE-NG's API has no explicit
vendor field anywhere — not on templates, not on nodes. `list_node_templates`,
`get_node_template`, `list_lab_nodes`, and the numbered lists shown by
`delete_lab_node` all include a best-effort `vendor` label instead,
extracted from the template's description text (e.g. `"Cisco CSR 1000V
(XE 16.x)"` → `"Cisco"`, `"Barraccuda NGIPS"` → `"Barracuda"`, collapsing
known EVE-NG typos/full-legal-names onto one canonical name) via a
curated alias map (`vendor._VENDOR_ALIASES`), with a first-word fallback
for anything not in it. Treat it as a helpful label, not authoritative
data — see `src/mcp_eveng/vendor.py`.

**`list_labs`**: always recursive, regardless of `path` — `list_labs()`
(default `path="/"`) walks the whole server; `list_labs("/User1")` walks
the tree starting from `/User1`, not just that one folder's immediate
contents. EVE-NG's API has no recursive-listing endpoint (confirmed
against the actual server source, `api.php`'s `apiGetFolders()` route —
it only ever returns one folder's immediate children), so `list_labs`
walks the tree itself, one request per folder, with loop protection:
every folder's `".."` entry is skipped, each
folder is only ever visited once even if referenced more than once, and
hard `max_depth`/`max_folders` ceilings guard against any unexpected API
response shape. Labs are deduplicated by path, since EVE-NG's virtual
`/Running` folder can otherwise list the same lab twice. `search`, if
given, is a case-insensitive substring match against each lab's path or
file name — the same matching convention (and the same `_lab_matches`
helper) as `delete_lab`/`open_lab`; empty (the default) matches
everything found under `path`.

## Deleting things requires confirmation

Every delete tool (`delete_folder`, `delete_user`, `delete_lab_network`,
`delete_lab_node`, `delete_lab`) goes through the same **search → select →
confirm** flow — up to three calls, no special MCP host capability
required:

1. **Call with just the search string.** Nothing is deleted.
   - No matches: reported, nothing else happens.
   - Exactly one match: reported as a 1-item list; call again with
     `confirm=true` to delete it.
   - More than one match: the full numbered list is reported, and you're
     asked to reply with `selection` — the number(s) and/or exact name(s)
     of the item(s) you want.
2. **(only if there were multiple matches) Call again with `selection`
   set.** The search is re-run fresh and `selection` is resolved against
   the current results; the resolved item(s) are reported back as a new,
   narrowed numbered list. Call again with the same `selection` plus
   `confirm=true` to delete them.
3. **Call with `confirm=true`** (and the same `selection`, if one was
   used) to actually delete.

If you (or the person you're chatting with) reply with nothing, or with
something that doesn't resolve to a real item, the tool responds with an
error/selection prompt and **nothing is deleted** — there's no way to fall
through to a deletion by accident.

This deliberately does **not** use
[MCP elicitation](https://modelcontextprotocol.io/specification/2025-06-18#features)
(`ctx.elicit(...)`). Earlier versions of this project did, but **Claude
Desktop does not implement MCP elicitation at all** — confirmed via
[anthropics/claude-code#41110](https://github.com/anthropics/claude-code/issues/41110):
*"Claude Code CLI supports MCP elicitation, but the Claude Desktop app does
not. Elicitation is only available in the CLI."* Calling `ctx.elicit()`
against Claude Desktop errors out immediately, which made every delete
tool silently inert there. The search/select/confirm flow above needs no
special capability — every step is just an ordinary tool call with
ordinary parameters, mediated by whatever's driving the conversation (the
LLM relays the numbered list, gets your reply, and makes the next call).

Every delete tool also:
- **Requires a non-empty search string** — call it with nothing supplied
  and it fails immediately with a message explaining what's needed, before
  anything is searched.
- **Matches as a case-insensitive substring, never an id.** "test" matches
  "test.unl", "testing.unl", and "/User1/test.unl" alike — it just needs to
  appear anywhere in the name/path being searched. A network or node's
  numeric id is *never* matched against, even though it's shown in the
  numbered list for reference (e.g. `canvas-4 (id 11)`) — only its name.
  A broad substring can match many items at once (e.g. `"canvas"` matching
  every `canvas-N` node in a lab); the search/select/confirm flow is what
  keeps that safe.
- **Selection tokens** (in `selection`) are separated by spaces and/or
  commas, and each one is either a list number from the most recent
  listing, or an item's exact name/path (case-insensitive, not a
  substring this time — it must match exactly one item).

What each tool matches against, whether it allows multiple items per call,
and its search scope:

| Tool | Matches on | Multiple at once? | Searches |
| --- | --- | --- | --- |
| `delete_folder` | Folder **path** substring | No | Recursively (`search_path`, default whole server) |
| `delete_user` | Username substring | No | All users |
| `delete_lab_network` | Network **name** substring (never id) | **Yes** | One lab |
| `delete_lab_node` | Node **name** substring (never id) | **Yes** | One lab |
| `delete_lab` | Lab **path or name** substring | No | Recursively (`search_path`, default whole server) |

**Only `delete_lab_network` and `delete_lab_node` support selecting more
than one item in a call.** For the other three, if `selection` resolves to
more than one item, the call is refused with an error listing the current
matches — you narrow the search or selection down to exactly one.

**`delete_folder` refuses to delete a non-empty folder**, reporting its
contents instead of deleting it. It searches the whole tree (not just one
directory) since matching on a path fragment can't assume which parent
folder to look in the way an exact path could.

**`delete_lab` never deletes more than one lab in a single call**, even
when several labs share matching text in different folders — this is
deliberately stricter than the other tools, matching its status as the
most consequential delete tool in the set. It's also the only delete tool
disabled by default (see "Controlling which tools are exposed") — unlike
`delete_folder`/`delete_lab_node`/`delete_lab_network`, deleting an entire
lab is a more severe, harder-to-recover-from action than deleting one
thing inside it.

⚠️ **This has not been exercised against a live EVE-NG server yet** — the
logic is covered by unit tests, but please verify the actual flow
end-to-end before relying on it for anything you can't afford to lose.

## HTTPS and API keys

#### `MCP_API_KEY` and `MCP_TLS_*`: optional extra security

Neither is required — `MCP_ALLOWED_HOSTS` above is the only thing this
server enforces by default. Both are opt-in for anyone who wants more than
that, e.g. a `--http` deployment reachable beyond localhost.

`MCP_API_KEY`, if set, requires every `--sse`/`--http` request to present
it via `Authorization: Bearer <key>`, or the request gets a `401` before
it ever reaches the MCP handler. Checked with a constant-time comparison,
not `==`, so a wrong guess can't be narrowed down via response timing.
Through [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) (see the
install guides' streamable-http examples), add it as a header:

```json
"args": ["-y", "mcp-remote@latest", "http://192.168.1.100:8000/mcp", "--header", "Authorization:${AUTH_HEADER}"],
"env": {"AUTH_HEADER": "Bearer <your MCP_API_KEY value>"}
```

`MCP_TLS_CERT_PATH`/`MCP_TLS_KEY_PATH` (both required together, or leave
both unset) serve `--sse`/`--http` over HTTPS instead of plain HTTP.
`MCP_TLS_KEY_PASSWORD` is only needed if the private key file itself is
encrypted. Requires this server's own certificate to be one the *client*
trusts — for a self-signed cert in a lab, setting
`NODE_TLS_REJECT_UNAUTHORIZED=0` in `mcp-remote`'s own `env` block skips
verification (a standard Node.js setting, not specific to `mcp-remote`,
so it affects any TLS connection that process makes); use a CA-signed
certificate for anything beyond that.

If `MCP_TLS_CERT_PATH` points at a certificate file inclusive of
certificate chain, with the CA certificate below it — confirmed
directly: with the CA cert first, the server fails to start with
`[X509: KEY_VALUES_MISMATCH] key values mismatch`, since the *first*
certificate in the file is what OpenSSL matches against your private
key, and the private key belongs to the server certificate, not the CA.
This is a universal PEM chain-file convention (the same order
Apache/nginx/every OpenSSL-based server expects), not specific to this
project.

For running the server and configuring it in Claude Desktop / Claude
Code (both stdio and streamable-http), see the Linux/macOS or Windows
guide — the exact commands and JSON differ enough between platforms
(path syntax, shell env-var syntax, and how each OS handles `PATH` for
GUI-launched subprocesses) that they're kept there rather than
duplicated here.
