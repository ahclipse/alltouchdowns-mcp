"""The server as an MCP client sees it, through the SDK's in-memory client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import ClassVar

import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent

from alltouchdowns_mcp import ATTRIBUTION, legal
from alltouchdowns_mcp.config import Settings
from alltouchdowns_mcp.server import create_server
from tests.conftest import FIXTURE_DB

pytestmark = pytest.mark.anyio

TOOLS = [
    "find_players",
    "get_player",
    "search_touchdowns",
    "get_game",
    "list_games",
    "get_leaderboard",
]

# One ordinary call per tool.
CALLS: dict[str, dict] = {
    "find_players": {"query": "tomlinson"},
    "get_player": {"slug": "ladainian-tomlinson"},
    "search_touchdowns": {"team": "San Diego", "season": 2007, "limit": 3},
    "get_game": {"game_id": "2007-21-NYG-NE"},
    "list_games": {"season": 2019, "week": 1},
    "get_leaderboard": {"season": 2019, "limit": 3},
}


@pytest.fixture
async def client() -> AsyncIterator[Client]:
    server = create_server(Settings(db_path=FIXTURE_DB))
    async with Client(server) as connected:
        yield connected


def text_of(result: CallToolResult) -> str:
    (block,) = result.content
    assert isinstance(block, TextContent)
    return block.text


# --- What the client model reads before calling anything -------------------------------------


async def test_six_read_only_tools_with_output_schemas(client: Client) -> None:
    tools = (await client.list_tools()).tools

    assert [tool.name for tool in tools] == TOOLS
    for tool in tools:
        assert tool.description and tool.title
        assert tool.output_schema is not None
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False


async def test_everything_a_client_reads_up_front_is_clean_and_attributed(client: Client) -> None:
    tools = (await client.list_tools()).tools
    published = json.dumps([tool.model_dump(mode="json") for tool in tools])

    # No allowlist here: tool descriptions and schemas never contain a person's name.
    assert legal.find_banned(published, allow_names=False) == []
    assert legal.find_banned(client.instructions or "", allow_names=False) == []
    assert ATTRIBUTION in (client.instructions or "")
    assert client.server_info is not None
    assert ATTRIBUTION in (client.server_info.description or "")


async def test_instructions_state_the_seasons_actually_loaded(client: Client) -> None:
    assert "for seasons 2007 and 2019" in (client.instructions or "")
    assert "Passes thrown are not recorded" in (client.instructions or "")


# --- Every result ----------------------------------------------------------------------------


@pytest.mark.parametrize("tool", TOOLS)
async def test_every_tool_returns_attributed_structured_output(client: Client, tool: str) -> None:
    result = await client.call_tool(tool, CALLS[tool])

    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["source"]["attribution"] == ATTRIBUTION
    assert result.structured_content["source"]["seasons"] == "2007 and 2019"
    # The text a model reads is the same data, as compact JSON.
    assert json.loads(text_of(result)) == result.structured_content
    assert legal.find_banned(text_of(result)) == []


async def test_a_search_of_one_side_shows_the_other_as_null_to_the_client(client: Client) -> None:
    """San Diego reached the 2007 playoffs. A regular-season search must not say it scored
    0 touchdowns there, and the null has to pass the tool's published output schema."""
    arguments = {"team": "San Diego", "season": 2007, "season_type": "regular", "limit": 1}

    result = await client.call_tool("search_touchdowns", arguments)

    assert not result.is_error
    assert result.structured_content is not None
    matched = result.structured_content["matched"]
    assert matched == {"regular_season": 49, "postseason": None, "total": 49}
    assert '"postseason":null' in text_of(result)


@pytest.mark.parametrize(
    ("tool", "arguments", "code"),
    [
        ("search_touchdowns", {"team": "Chiefs"}, "unknown_team"),
        ("search_touchdowns", {"team": "Los Angeles"}, "ambiguous_team"),
        ("search_touchdowns", {"season": "the Chiefs in 2019"}, "invalid_argument"),
        ("search_touchdowns", {"td_type": "passing"}, "invalid_argument"),
        ("search_touchdowns", {"limit": 500}, "invalid_argument"),
        ("get_leaderboard", {"season": 1998}, "not_covered"),
        ("get_player", {"slug": "Chiefs"}, "unknown_player"),
        ("get_player", {}, "invalid_argument"),
        ("get_game", {"season": 2007}, "invalid_argument"),
        ("list_games", {"season": 2007, "cursor": "Chiefs"}, "bad_cursor"),
        ("Chiefs", {}, "unknown_tool"),
    ],
)
async def test_every_error_is_coded_attributed_and_never_repeats_input(
    client: Client, tool: str, arguments: dict, code: str
) -> None:
    result = await client.call_tool(tool, arguments)

    text = text_of(result)
    assert result.is_error
    assert result.structured_content is not None
    assert result.structured_content["error"]["code"] == code
    assert result.structured_content["attribution"] == ATTRIBUTION
    assert "Chiefs" not in str(result.structured_content)
    assert text.startswith(f"{code}: ")
    assert text.endswith(ATTRIBUTION)
    assert "Chiefs" not in text and "500" not in text
    assert legal.find_banned(text) == []


async def test_error_for_a_wrong_enum_value_lists_the_valid_ones(client: Client) -> None:
    result = await client.call_tool("search_touchdowns", {"td_type": "passing"})

    assert "'receiving'" in text_of(result) and "'rushing'" in text_of(result)


async def test_client_and_server_agree_on_the_current_protocol(client: Client) -> None:
    assert client.protocol_version == "2026-07-28"


async def test_descriptions_are_tidy_and_every_parameter_is_described(client: Client) -> None:
    for tool in (await client.list_tools()).tools:
        assert tool.description is not None
        assert "\n    " not in tool.description  # docstring indentation was removed
        for name, schema in tool.input_schema["properties"].items():
            assert schema.get("description"), f"{tool.name}.{name} has no description"


# --- Review findings -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_leaderboard", {"year": 2019, "limit": 1}),  # a natural guess for "season"
        ("get_leaderboard", {"season": 2019, "position": "TE"}),  # not something it can filter
        ("search_touchdowns", {"player_name": "Patrick Mahomes"}),
        ("list_games", {"season": 2019, "Chiefs": True}),
    ],
)
async def test_an_argument_the_tool_does_not_have_is_refused_not_ignored(
    client: Client, tool: str, arguments: dict
) -> None:
    """Ignoring it would return the unfiltered answer, which looks exactly like a real one."""
    result = await client.call_tool(tool, arguments)

    text = text_of(result)
    assert result.is_error and text.startswith("invalid_argument: ")
    assert "season" in text  # the valid names are listed
    for unknown in ("year", "position", "player_name", "Chiefs"):
        assert unknown not in text.replace("player, ", "")  # the caller's name is not repeated


async def test_a_client_is_told_that_a_game_s_touchdown_count_is_both_teams(client: Client) -> None:
    """The count sits beside both teams' scores, and nothing else says whose it is."""
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert "both teams together" in (tools["list_games"].description or "")
    for name in ("list_games", "get_game"):
        schema = json.dumps(tools[name].output_schema)
        assert "Touchdowns recorded for the game, both teams together." in schema, name
        # A game whose records are missing lists 0 beside a score that shows touchdowns.
        assert "touchdowns_incomplete is true the records are missing and this is 0" in schema


async def test_a_leaderboard_for_one_type_says_so_to_the_client(client: Client) -> None:
    arguments = {"season": 2019, "td_type": "rushing", "team": "Kansas City", "limit": 1}
    result = await client.call_tool("get_leaderboard", arguments)

    assert result.structured_content is not None
    assert result.structured_content["ranked_by"] == (
        "regular-season touchdowns of type 'rushing' for Kansas City in the 2019 season"
    )
    tool = {t.name: t for t in (await client.list_tools()).tools}["get_leaderboard"]
    described = " ".join((tool.description or "").split())  # the docstring is wrapped
    assert "every count in the rows is for that type or team only" in described
    # The field's own description must not claim more: a row always shows both parts of the
    # season, whichever one the ranking used.
    assert tool.output_schema is not None
    field = " ".join(tool.output_schema["properties"]["ranked_by"]["description"].split())
    assert "The type, team and seasons narrow every count in `rows`" in field
    assert "each row still shows regular season and postseason separately" in field


async def test_per_season_leaderboard_through_the_client(client: Client) -> None:
    result = await client.call_tool("get_leaderboard", {"per_season": True, "limit": 1})

    assert result.structured_content is not None
    assert result.structured_content["rows"][0]["season"] == 2007
    assert "single season" in result.structured_content["ranked_by"]


async def test_exit_gate_refuses_a_result_it_does_not_recognise() -> None:
    from alltouchdowns_mcp.guard import ExitGate

    class Context:
        method = "tools/call"
        request_id = 1
        params: ClassVar[dict] = {"name": "get_game", "arguments": {}}

    async def unexpected_shape(ctx: object) -> dict:
        return {"something": "else"}

    result = await ExitGate()(Context(), unexpected_shape)  # type: ignore[arg-type]

    assert isinstance(result, CallToolResult) and result.is_error
    assert text_of(result).startswith("internal_error:")
