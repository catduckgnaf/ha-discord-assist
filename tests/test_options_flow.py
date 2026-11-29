from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.discord_assist.const import (
    CONF_AGENT_ID,
    CONF_AGENT_MAP_CHANNEL,
    CONF_AGENT_MAP_USER,
    CONF_BOT_ID,
    CONF_CHANNEL_IDLE_MINUTES,
    CONF_CHANNELS,
    CONF_CONVERSATION_SCOPE,
    CONF_FALLBACK_USER,
    CONF_PROFILE_ROLE_MAP,
    CONF_PROFILE_USER_MAP,
    CONF_PROFILES,
    CONF_ROOM_MAP,
    CONF_TOKEN,
    CONF_USER_MAP,
    DOMAIN,
)


@pytest.fixture(autouse=True)
async def auto_enable_custom_integrations(
    enable_custom_integrations, setup_core_components
):
    """Load the custom integration so its options flow is discoverable."""
    yield


def _entry(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="botid-1",
        data={CONF_TOKEN: "tok", CONF_BOT_ID: "botid-1"},
        options=options or {CONF_AGENT_ID: "conversation.ollama", CONF_USER_MAP: {}},
    )
    entry.add_to_hass(hass)
    return entry


async def test_options_menu_shown(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert set(result["menu_options"]) == {
        "settings",
        "add_user_map",
        "remove_user_map",
        "add_room",
        "remove_room",
        "add_channel_idle",
        "remove_channel_idle",
        "add_agent_user",
        "remove_agent_user",
        "add_agent_channel",
        "remove_agent_channel",
        "remove_note",
        "add_profile",
        "edit_profile",
        "remove_profile",
        "add_profile_map",
        "remove_profile_map",
    }


async def test_options_settings_updates(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[("555", "Home / #general")]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_AGENT_ID: "conversation.ollama", CONF_CHANNELS: ["555"]},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_CHANNELS] == ["555"]


async def test_options_settings_conversation_scope(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_AGENT_ID: "conversation.ollama", CONF_CONVERSATION_SCOPE: "user"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_CONVERSATION_SCOPE] == "user"


async def test_add_user_mapping(hass: HomeAssistant):
    entry = _entry(hass)
    fake_user = SimpleNamespace(
        id="ha-user-1", name="Alice", is_active=True, system_generated=False
    )
    with patch.object(
        hass.auth, "async_get_users", AsyncMock(return_value=[fake_user])
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_user_map"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"discord_user_id": "7", CONF_FALLBACK_USER: "ha-user-1"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_USER_MAP] == {"7": "ha-user-1"}


async def test_add_user_mapping_rejects_non_numeric_discord_id(hass: HomeAssistant):
    entry = _entry(hass)
    fake_user = SimpleNamespace(
        id="ha-user-1", name="Alice", is_active=True, system_generated=False
    )
    with patch.object(
        hass.auth, "async_get_users", AsyncMock(return_value=[fake_user])
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_user_map"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"discord_user_id": "not-a-number", CONF_FALLBACK_USER: "ha-user-1"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_user_id"}
    # No mapping was created
    assert entry.options.get(CONF_USER_MAP, {}) == {}


async def test_remove_user_mapping(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {"7": "ha-user-1", "8": "ha-user-2"},
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_user_map"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"discord_user_id": "7"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_USER_MAP] == {"8": "ha-user-2"}


async def test_add_room_channel(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[("555", "Home / #den")]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_room"}
        )
        assert result["step_id"] == "add_room"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"channel_id": "555", "device_id": "dev-den"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_ROOM_MAP] == {"555": "dev-den"}


async def test_add_room_rejects_bad_channel_id(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_room"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"channel_id": "den", "device_id": "dev-den"}
        )
    assert result["errors"] == {"base": "invalid_channel_id"}


async def test_remove_room_channel(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_ROOM_MAP: {"555": "dev-den", "556": "dev-kitchen"},
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_room"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"channel_id": "555"}
    )
    assert entry.options[CONF_ROOM_MAP] == {"556": "dev-kitchen"}


async def test_add_agent_for_user(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_agent_user"}
    )
    assert result["step_id"] == "add_agent_user"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"discord_user_id": "7", CONF_AGENT_ID: "conversation.kids"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_AGENT_MAP_USER] == {"7": "conversation.kids"}


async def test_add_agent_for_user_rejects_non_numeric_id(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_agent_user"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"discord_user_id": "nope", CONF_AGENT_ID: "conversation.kids"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_user_id"}
    assert entry.options.get(CONF_AGENT_MAP_USER, {}) == {}


async def test_remove_agent_for_user(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_AGENT_MAP_USER: {"7": "conversation.kids", "8": "conversation.x"},
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_agent_user"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"discord_user_id": "7"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_AGENT_MAP_USER] == {"8": "conversation.x"}


async def test_remove_agent_for_user_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_agent_user"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_user_agents"


async def test_add_agent_for_channel(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[("555", "Home / #kids")]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_agent_channel"}
        )
        assert result["step_id"] == "add_agent_channel"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"channel_id": "555", CONF_AGENT_ID: "conversation.kids"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_AGENT_MAP_CHANNEL] == {"555": "conversation.kids"}


async def test_add_agent_for_channel_rejects_bad_channel_id(hass: HomeAssistant):
    entry = _entry(hass)
    with patch(
        "custom_components.discord_assist.config_flow.list_text_channels",
        new=AsyncMock(return_value=[]),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "add_agent_channel"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"channel_id": "kids", CONF_AGENT_ID: "conversation.kids"},
        )
    assert result["errors"] == {"base": "invalid_channel_id"}
    assert entry.options.get(CONF_AGENT_MAP_CHANNEL, {}) == {}


async def test_remove_agent_for_channel(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_AGENT_MAP_CHANNEL: {"555": "conversation.kids"},
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_agent_channel"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"channel_id": "555"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    assert entry.options[CONF_AGENT_MAP_CHANNEL] == {}


async def test_remove_agent_for_channel_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_agent_channel"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_channel_agents"


async def test_remove_room_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_room"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_rooms"


async def test_remove_channel_idle_override(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_CHANNEL_IDLE_MINUTES: {"555": 45, "556": 5},
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_channel_idle"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"channel_id": "555"}
    )
    assert entry.options[CONF_CHANNEL_IDLE_MINUTES] == {"556": 5}


async def test_remove_channel_idle_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_channel_idle"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_channel_idle"


async def test_remove_note_lists_and_removes(hass: HomeAssistant):
    from custom_components.discord_assist.notes import NotesStore

    entry = _entry(hass)
    store = NotesStore(hass, entry.entry_id)
    await store.async_add_note(7, "do not ask first")
    await store.async_add_note(7, "all the lights means all lights")
    await store.async_add_note(8, "someone else")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_note"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "remove_note"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"note_key": "7:1"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Let the reload the options save schedules finish inside the test.
    await hass.async_block_till_done()
    fresh = NotesStore(hass, entry.entry_id)
    assert await fresh.async_notes_for(7) == ["all the lights means all lights"]
    assert await fresh.async_notes_for(8) == ["someone else"]


async def test_remove_note_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_note"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_notes"


# --- Access profiles (issue #12) -------------------------------------------

_FAKE_USER = SimpleNamespace(
    id="ha-kids", name="Kids", is_active=True, system_generated=False
)


def _patch_users(hass):
    return patch.object(
        hass.auth, "async_get_users", AsyncMock(return_value=[_FAKE_USER])
    )


async def _goto(hass, entry, step):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_add_profile(hass: HomeAssistant):
    entry = _entry(hass)
    with _patch_users(hass):
        result = await _goto(hass, entry, "add_profile")
        assert result["step_id"] == "add_profile"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "name": "kids",
                "ha_user": "ha-kids",
                "channels": "222, 333",
                "dms": False,
                "quiet_hours": "21:00-07:00",
                "rate_limit": 5,
                "agent": "conversation.home_assistant",
                "areas": "playroom",
                "domains": "light",
                "confirm": "cover",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    profile = entry.options[CONF_PROFILES]["kids"]
    assert profile["ha_user"] == "ha-kids"
    assert profile["channels"] == ["222", "333"]
    assert profile["dms"] is False
    assert profile["quiet_hours"] == "21:00-07:00"
    assert profile["rate_limit"] == 5
    assert profile["agent"] == "conversation.home_assistant"
    assert profile["areas"] == ["playroom"]
    assert profile["domains"] == ["light"]
    assert profile["confirm"] == ["cover"]


async def test_add_profile_rejects_bad_values_and_duplicate(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {"kids": {"ha_user": "ha-kids"}},
        },
    )
    with _patch_users(hass):
        result = await _goto(hass, entry, "add_profile")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"name": "kids", "ha_user": "ha-kids"}
        )
        assert result["errors"] == {"base": "profile_exists"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "teens", "ha_user": "ha-kids", "channels": "den"},
        )
        assert result["errors"] == {"base": "invalid_channel_id"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "teens", "ha_user": "ha-kids", "quiet_hours": "not-hours"},
        )
        assert result["errors"] == {"base": "invalid_quiet_hours"}
    assert "teens" not in entry.options[CONF_PROFILES]


async def test_add_deny_profile(hass: HomeAssistant):
    entry = _entry(hass)
    with _patch_users(hass):
        result = await _goto(hass, entry, "add_profile")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"name": "deny"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PROFILES]["deny"]["ha_user"] is None


async def test_edit_profile_two_step_preserves_existing_fields(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {
                "kids": {
                    "ha_user": "ha-kids",
                    "channels": ["1"],
                    "quiet_hours": "21:00-07:00",
                    "areas": ["playroom"],
                }
            },
        },
    )
    with _patch_users(hass):
        result = await _goto(hass, entry, "edit_profile")
        assert result["step_id"] == "edit_profile"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"name": "kids"}
        )
        assert result["step_id"] == "edit_profile_details"
        suggested = {
            key.schema: key.description["suggested_value"]
            for key in result["data_schema"].schema
            if getattr(key, "description", None)
            and "suggested_value" in key.description
        }
        assert suggested["ha_user"] == "ha-kids"
        assert suggested["channels"] == "1"
        assert suggested["quiet_hours"] == "21:00-07:00"
        assert suggested["areas"] == "playroom"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "ha_user": "ha-kids",
                "channels": "222",
                "dms": True,
                "quiet_hours": "21:00-07:00",
                "areas": "playroom",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    profile = entry.options[CONF_PROFILES]["kids"]
    assert profile["ha_user"] == "ha-kids"
    assert profile["channels"] == ["222"]
    assert profile["quiet_hours"] == "21:00-07:00"
    assert profile["areas"] == ["playroom"]


async def test_edit_profile_aborts_when_none(hass: HomeAssistant):
    entry = _entry(hass)
    result = await _goto(hass, entry, "edit_profile")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_profiles"


async def test_remove_profile_drops_its_mappings(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {
                "kids": {"ha_user": "ha-kids"},
                "family": {"ha_user": "ha-family"},
            },
            CONF_PROFILE_USER_MAP: {"1": "kids", "2": "family"},
            CONF_PROFILE_ROLE_MAP: {"50": "kids"},
        },
    )
    result = await _goto(hass, entry, "remove_profile")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "kids"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert set(entry.options[CONF_PROFILES]) == {"family"}
    assert entry.options[CONF_PROFILE_USER_MAP] == {"2": "family"}
    assert entry.options[CONF_PROFILE_ROLE_MAP] == {}


async def test_add_profile_map_user_and_role(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {"kids": {"ha_user": "ha-kids"}},
        },
    )
    result = await _goto(hass, entry, "add_profile_map")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"kind": "user", "target_id": "7", "profile": "kids"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PROFILE_USER_MAP] == {"7": "kids"}

    result = await _goto(hass, entry, "add_profile_map")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"kind": "role", "target_id": "50", "profile": "kids"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PROFILE_ROLE_MAP] == {"50": "kids"}


async def test_add_profile_map_rejects_bad_ids(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {"kids": {"ha_user": "ha-kids"}},
        },
    )
    result = await _goto(hass, entry, "add_profile_map")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"kind": "role", "target_id": "family-role", "profile": "kids"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_role_id"}
    # An unknown profile cannot be submitted at all: the profile field is
    # a selector limited to the defined profiles.


async def test_remove_profile_map(hass: HomeAssistant):
    entry = _entry(
        hass,
        options={
            CONF_AGENT_ID: "conversation.ollama",
            CONF_USER_MAP: {},
            CONF_PROFILES: {"kids": {"ha_user": "ha-kids"}},
            CONF_PROFILE_USER_MAP: {"7": "kids", "8": "kids"},
        },
    )
    result = await _goto(hass, entry, "remove_profile_map")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"kind": "user", "target_id": "7"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PROFILE_USER_MAP] == {"8": "kids"}
