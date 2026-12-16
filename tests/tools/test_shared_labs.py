from __future__ import annotations

from unittest.mock import AsyncMock

from mcp_eveng.exceptions import EvengAPIError
from mcp_eveng.tools import shared_labs

PRO = {"status": "success", "data": {"version": "6.5.0-27-PRO"}}
COMMUNITY = {"status": "success", "data": {"version": "6.2.0-4"}}

# Shaped like a real PRO `GET /folders/Shared` response.
FOLDERS_AND_LABS = {
    "status": "success",
    "data": {
        "folders": [{"name": "..", "path": "/"}, {"name": "Cisco SD-WAN", "path": "/Shared/Cisco SD-WAN"}],
        "labs": [
            {
                "file": "EVPN_VXLAN_L2_L3.unl (username.ai)",
                "path": "/Users/username/ai/EVPN_VXLAN_L2_L3.unl",
                "spy": 18,
            },
            {"file": "SRMPLS.unl (usernameb.ai)", "path": "/Users/usernameb/SRMPLS.unl", "spy": 13},
            {"file": "plain.unl", "path": "/Shared/plain.unl"},  # sits in /Shared itself: not shared *with* you
        ],
    },
}


def make_client(listing: dict = FOLDERS_AND_LABS, edition: dict = PRO) -> AsyncMock:
    client = AsyncMock()
    client.get_status.return_value = edition
    client.list_folder.return_value = listing
    client.get_lab.return_value = {"status": "success", "data": {"name": "SRMPLS", "lock": 0, "shared": []}}
    return client


# -- list_shared_lab ---------------------------------------------------------


async def test_list_shared_lab_returns_only_labs_shared_with_me() -> None:
    client = make_client()

    result = await shared_labs.list_shared_lab(client)

    client.list_folder.assert_awaited_once_with("/Shared")
    assert result["status"] == "success"
    names = [lab["name"] for lab in result["data"]["labs"]]
    assert names == ["EVPN_VXLAN_L2_L3 (username.ai)", "SRMPLS (usernameb.ai)"]  # no folders, no plain.unl
    assert result["data"]["count"] == 2
    entry = result["data"]["labs"][1]
    assert entry["owner"] == "usernameb.ai"
    assert entry["lab_path"] == "/Users/usernameb/SRMPLS.unl"
    assert entry["spy"] == 13


async def test_list_shared_lab_message_teaches_the_naming_and_workflow() -> None:
    result = await shared_labs.list_shared_lab(make_client())

    assert "<lab name> (<owner username>)" in result["message"]
    assert "open_shared_lab" in result["message"]
    assert "lab_path" in result["message"]


async def test_list_shared_lab_empty() -> None:
    result = await shared_labs.list_shared_lab(make_client({"status": "success", "data": {"folders": [], "labs": []}}))

    assert result["status"] == "success"
    assert result["data"]["count"] == 0


async def test_list_shared_lab_refused_on_community() -> None:
    client = make_client(edition=COMMUNITY)

    result = await shared_labs.list_shared_lab(client)

    assert result["status"] == "error"
    assert "PRO" in result["message"]
    client.list_folder.assert_not_awaited()


# -- open_shared_lab ---------------------------------------------------------


async def test_open_shared_lab_by_ui_name_loads_context_then_lab() -> None:
    client = make_client()
    order: list[str] = []
    client.load_lab_context.side_effect = lambda *a: order.append("context")
    client.get_lab.side_effect = lambda *a: order.append("lab") or {"data": {"name": "SRMPLS", "lock": 0}}

    result = await shared_labs.open_shared_lab(client, "SRMPLS (usernameb.ai)")

    assert order == ["context", "lab"]
    client.load_lab_context.assert_awaited_once_with("/Users/usernameb/SRMPLS.unl", 13)
    client.get_lab.assert_awaited_once_with("/Users/usernameb/SRMPLS.unl")
    assert result["status"] == "success"
    assert result["data"]["lab_path"] == "/Users/usernameb/SRMPLS.unl"
    assert result["data"]["owner"] == "usernameb.ai"
    assert result["data"]["shared_context_loaded"] is True
    assert "Shared context loaded" in result["message"]
    assert "Never use a /Shared/... path" in result["message"]


async def test_open_shared_lab_keeps_eveng_shared_key() -> None:
    result = await shared_labs.open_shared_lab(make_client(), "SRMPLS (usernameb.ai)")

    assert result["data"]["shared"] == []


async def test_open_shared_lab_accepts_unl_extension_and_any_case() -> None:
    result = await shared_labs.open_shared_lab(make_client(), "srmpls.unl (USERNAMEB.AI)")

    assert result["status"] == "success"


async def test_open_shared_lab_partial_name_with_one_match_works() -> None:
    result = await shared_labs.open_shared_lab(make_client(), "VXLAN")

    assert result["status"] == "success"
    assert result["data"]["lab_path"] == "/Users/username/ai/EVPN_VXLAN_L2_L3.unl"


async def test_open_shared_lab_missing_name_explains_naming_and_lists_labs() -> None:
    client = make_client()

    result = await shared_labs.open_shared_lab(client, "")

    assert result["status"] == "error"
    assert "<lab name> (<owner username>)" in result["message"]
    assert "SRMPLS (usernameb.ai)" in result["message"]
    client.load_lab_context.assert_not_awaited()


async def test_open_shared_lab_no_match_explains_naming_and_lists_labs() -> None:
    client = make_client()

    result = await shared_labs.open_shared_lab(client, "nope (nobody)")

    assert result["status"] == "error"
    assert "<lab name> (<owner username>)" in result["message"]
    assert "EVPN_VXLAN_L2_L3 (username.ai)" in result["message"]
    assert result["data"]["available"] == ["EVPN_VXLAN_L2_L3 (username.ai)", "SRMPLS (usernameb.ai)"]
    client.get_lab.assert_not_awaited()


async def test_open_shared_lab_does_not_open_a_lab_that_is_not_shared_with_me() -> None:
    result = await shared_labs.open_shared_lab(make_client(), "plain")

    assert result["status"] == "error"


async def test_open_shared_lab_same_name_two_owners_requires_selection() -> None:
    listing = {
        "status": "success",
        "data": {
            "folders": [],
            "labs": [
                {"file": "Lab.unl (alice.ai)", "path": "/Users/alice/Lab.unl", "spy": 5},
                {"file": "Lab.unl (bob.ai)", "path": "/Users/bob/Lab.unl", "spy": 7},
            ],
        },
    }
    client = make_client(listing)

    first = await shared_labs.open_shared_lab(client, "lab")
    assert first["status"] == "selection_required"
    assert "Lab (alice.ai)" in first["message"]
    client.load_lab_context.assert_not_awaited()

    by_number = await shared_labs.open_shared_lab(client, "lab", selection="2")
    assert by_number["data"]["lab_path"] == "/Users/bob/Lab.unl"
    client.load_lab_context.assert_awaited_once_with("/Users/bob/Lab.unl", 7)

    by_name = await shared_labs.open_shared_lab(client, "lab", selection="Lab (alice.ai)")
    assert by_name["data"]["lab_path"] == "/Users/alice/Lab.unl"


async def test_open_shared_lab_exact_name_beats_longer_partial_match() -> None:
    listing = {
        "status": "success",
        "data": {
            "folders": [],
            "labs": [
                {"file": "Lab.unl (bob.ai)", "path": "/Users/bob/Lab.unl", "spy": 7},
                {"file": "Lab.unl (bob.ai2)", "path": "/Users/bob2/Lab.unl", "spy": 8},
            ],
        },
    }

    result = await shared_labs.open_shared_lab(make_client(listing), "Lab (bob.ai)")

    assert result["data"]["lab_path"] == "/Users/bob/Lab.unl"


async def test_open_shared_lab_invalid_selection_is_error() -> None:
    listing = {
        "status": "success",
        "data": {
            "folders": [],
            "labs": [
                {"file": "Lab.unl (alice.ai)", "path": "/Users/alice/Lab.unl", "spy": 5},
                {"file": "Lab.unl (bob.ai)", "path": "/Users/bob/Lab.unl", "spy": 7},
            ],
        },
    }

    result = await shared_labs.open_shared_lab(make_client(listing), "lab", selection="zzz")

    assert result["status"] == "error"


async def test_open_shared_lab_context_failure_is_a_warning() -> None:
    client = make_client()
    client.load_lab_context.side_effect = EvengAPIError("boom")

    result = await shared_labs.open_shared_lab(client, "SRMPLS (usernameb.ai)")

    assert result["status"] == "success"
    assert result["data"]["shared_context_loaded"] is False
    assert "NOT loaded" in result["message"]
    assert "Warning" in result["message"]


async def test_open_shared_lab_without_spy_skips_context_with_warning() -> None:
    listing = {
        "status": "success",
        "data": {"folders": [], "labs": [{"file": "A.unl (x.ai)", "path": "/Users/x/A.unl"}]},
    }
    client = make_client(listing)

    result = await shared_labs.open_shared_lab(client, "A (x.ai)")

    client.load_lab_context.assert_not_awaited()
    assert result["data"]["shared_context_loaded"] is False
    assert "spy" in result["message"]


async def test_open_shared_lab_reports_locked() -> None:
    client = make_client()
    client.get_lab.return_value = {"status": "success", "data": {"name": "SRMPLS", "lock": 1}}

    result = await shared_labs.open_shared_lab(client, "SRMPLS (usernameb.ai)")

    assert result["data"]["lock"] is True
    assert "locked" in result["message"]


async def test_open_shared_lab_refused_on_community() -> None:
    client = make_client(edition=COMMUNITY)

    result = await shared_labs.open_shared_lab(client, "x")

    assert result["status"] == "error"
    client.list_folder.assert_not_awaited()


async def test_open_lab_no_match_points_at_shared_tools() -> None:
    from mcp_eveng.tools import labs

    client = AsyncMock()
    client.list_all_labs.return_value = []

    result = await labs.open_lab(client, "SRMPLS (usernameb.ai)")

    assert "list_shared_lab" in result["message"]
    assert "open_shared_lab" in result["message"]
