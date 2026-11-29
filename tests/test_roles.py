"""Role resolution (#37): payload first, fetch fallback, fail closed."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.discord_assist.bot import DiscordAssistClient
from custom_components.discord_assist.const import (
    CONF_ROLE_MAP,
    DOMAIN,
    ISSUE_ROLE_RESOLUTION,
    issue_id,
)
from custom_components.discord_assist.conversation_cache import ConversationCache
from custom_components.discord_assist.conversation_router import ConversationRouter
from custom_components.discord_assist.roles import RoleResolution, RoleResolver
from tests.fake_discord import FakeDMChannel, FakeTextChannel


def _member(user_id, role_ids, *, positions=None):
    positions = positions or {}
    return SimpleNamespace(
        id=user_id,
        roles=[SimpleNamespace(id=r, position=positions.get(r, 0)) for r in role_ids],
    )


def _guild(guild_id=55, fetch=None):
    return SimpleNamespace(
        id=guild_id, fetch_member=fetch or AsyncMock(return_value=_member(7, []))
    )


def _router(hass, **overrides):
    defaults = dict(
        hass=hass,
        agent_id="conversation.ollama",
        language=None,
        channels={111},
        respond_dms=True,
        respond_mentions=True,
        allowlist=set(),
        user_map={},
        fallback_user=None,
        cache=ConversationCache(timedelta(minutes=15)),
        speaker_context=False,
    )
    defaults.update(overrides)
    return ConversationRouter(**defaults)


async def test_payload_roles_used_without_fetch():
    fetch = AsyncMock(side_effect=AssertionError("fetch must not be called"))
    resolver = RoleResolver()
    result = await resolver.resolve(
        author=_member(7, [10, 20]), guild=_guild(fetch=fetch)
    )
    assert result.role_ids == frozenset({10, 20})
    assert result.resolved is True
    fetch.assert_not_awaited()


async def test_fetch_fallback_when_author_carries_no_roles():
    fetch = AsyncMock(return_value=_member(7, [30]))
    resolver = RoleResolver()
    author = SimpleNamespace(id=7)  # plain User: no roles attribute
    result = await resolver.resolve(author=author, guild=_guild(fetch=fetch))
    assert result.role_ids == frozenset({30})
    assert result.resolved is True
    fetch.assert_awaited_once_with(7)


async def test_fetch_fallback_when_payload_roles_missing():
    fetch = AsyncMock(return_value=_member(7, [31]))
    resolver = RoleResolver()
    author = SimpleNamespace(id=7, roles=None)  # partial member, no role list
    result = await resolver.resolve(author=author, guild=_guild(fetch=fetch))
    assert result.role_ids == frozenset({31})
    fetch.assert_awaited_once_with(7)


async def test_cache_prevents_second_fetch_within_ttl():
    fetch = AsyncMock(return_value=_member(7, [30]))
    resolver = RoleResolver()
    guild = _guild(fetch=fetch)
    author = SimpleNamespace(id=7)
    first = await resolver.resolve(author=author, guild=guild)
    second = await resolver.resolve(author=author, guild=guild)
    assert first.role_ids == second.role_ids == frozenset({30})
    fetch.assert_awaited_once_with(7)


async def test_fetch_failure_fails_closed():
    fetch = AsyncMock(side_effect=RuntimeError("discord down"))
    resolver = RoleResolver()
    result = await resolver.resolve(
        author=SimpleNamespace(id=7), guild=_guild(fetch=fetch)
    )
    assert result.role_ids == frozenset()
    assert result.resolved is False


async def test_dm_has_no_roles_and_is_not_a_failure():
    fetch = AsyncMock(side_effect=AssertionError("no guild to fetch from"))
    resolver = RoleResolver()
    result = await resolver.resolve(author=SimpleNamespace(id=7), guild=None)
    assert result.role_ids == frozenset()
    assert result.resolved is True
    fetch.assert_not_awaited()


async def test_repair_issue_when_mapping_configured_and_resolution_fails(
    hass: HomeAssistant,
):
    router = _router(hass, role_map={10: "ha-a"}, entry_id="entry-1")
    guild = _guild(fetch=AsyncMock(side_effect=RuntimeError("discord down")))
    result = await router.role_ids_for(author=SimpleNamespace(id=7), guild=guild)
    assert result == frozenset()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1")
    )
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False


async def test_no_repair_issue_without_role_mapping(hass: HomeAssistant):
    router = _router(hass, entry_id="entry-1")
    guild = _guild(fetch=AsyncMock(side_effect=RuntimeError("discord down")))
    result = await router.role_ids_for(author=SimpleNamespace(id=7), guild=guild)
    assert result == frozenset()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1")
    )
    assert issue is None


async def test_repair_issue_cleared_by_later_success(hass: HomeAssistant):
    fetch = AsyncMock(side_effect=[RuntimeError("discord down"), _member(7, [10])])
    router = _router(hass, role_map={10: "ha-a"}, entry_id="entry-1")
    guild = _guild(fetch=fetch)
    author = SimpleNamespace(id=7)
    await router.role_ids_for(author=author, guild=guild)
    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1"))
        is not None
    )
    result = await router.role_ids_for(author=author, guild=guild)
    assert result == frozenset({10})
    assert (
        registry.async_get_issue(DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1"))
        is None
    )


def test_ha_user_for_role_mapping_precedence():
    router = _router(
        object(),
        user_map={1: "ha-a"},
        role_map={10: "ha-role"},
        allowlist={2},
        fallback_user="ha-fb",
    )
    # User mapping beats role mapping.
    assert router.ha_user_for(1, role_ids={10}) == "ha-a"
    # Role mapping applies when there is no user mapping.
    assert router.ha_user_for(9, role_ids={10}) == "ha-role"
    # Unmatched roles do not authorize.
    assert router.ha_user_for(9, role_ids={99}) is None
    assert router.ha_user_for(9) is None
    # Allowlist plus fallback still works as before.
    assert router.ha_user_for(2, role_ids={99}) == "ha-fb"


def test_from_entry_parses_role_map(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN, options={CONF_ROLE_MAP: {"10": "ha-a", "bad": "ha-b"}}
    )
    router = ConversationRouter.from_entry(hass, entry)
    assert router.role_map == {10: "ha-a"}
    assert router.role_mapping_configured is True
    assert router.entry_id == entry.entry_id
    assert router.has_authorized_users is True


def test_role_only_entry_has_authorized_users():
    router = _router(object(), role_map={10: "ha-role"})
    assert router.has_authorized_users is True
    empty_value = _router(object(), role_map={10: ""})
    assert empty_value.has_authorized_users is False


def test_highest_role_position_wins_and_ties_fail_closed():
    router = _router(object(), role_map={10: "ha-low", 20: "ha-high"})
    resolution = RoleResolution.from_roles([(10, 1), (20, 5)], resolved=True)
    assert router.ha_user_for(9, role_ids=resolution) == "ha-high"

    # Tied highest position with conflicting HA users refuses (fails closed).
    tied_conflict = RoleResolution.from_roles([(10, 3), (20, 3)], resolved=True)
    assert router.ha_user_for(9, role_ids=tied_conflict) is None
    assert router.ha_user_for(9, role_ids={10, 20}) is None

    # Tied highest position pointing to the same HA user is allowed.
    same_target = _router(object(), role_map={10: "ha-same", 20: "ha-same"})
    assert same_target.ha_user_for(9, role_ids=tied_conflict) == "ha-same"


async def test_repair_issue_cleared_after_reload(hass: HomeAssistant):
    """A new router instance (after options reload) still clears the issue."""
    first_router = _router(hass, role_map={10: "ha-a"}, entry_id="entry-1")
    failing_guild = _guild(fetch=AsyncMock(side_effect=RuntimeError("discord down")))
    await first_router.role_ids_for(author=SimpleNamespace(id=7), guild=failing_guild)
    registry = ir.async_get(hass)
    assert (
        registry.async_get_issue(DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1"))
        is not None
    )

    # Simulate an options reload creating a fresh router with _role_issue_reported=None.
    reloaded_router = _router(hass, role_map={10: "ha-a"}, entry_id="entry-1")
    ok_guild = _guild(fetch=AsyncMock(return_value=_member(7, [10])))
    await reloaded_router.role_ids_for(author=SimpleNamespace(id=7), guild=ok_guild)
    assert (
        registry.async_get_issue(DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, "entry-1"))
        is None
    )


async def test_message_path_authorizes_via_role_mapping(
    hass: HomeAssistant, monkeypatch
):
    router = _router(hass, role_map={10: "ha-role"}, channels={111})
    router.process_detailed = AsyncMock(
        return_value=SimpleNamespace(speech="Done.", continue_conversation=False)
    )
    with patch("discord.Client.__init__", return_value=None):
        client = DiscordAssistClient(
            hass=hass, router=router, status_signal="test_signal"
        )
    monkeypatch.setattr(
        type(client), "user", property(lambda self: SimpleNamespace(id=999))
    )
    channel = FakeTextChannel(id=111)
    author = _member(7, [10], positions={10: 5})
    author.bot = False
    author.display_name = "Alice"
    msg = channel.receive_message("turn on the light", author=author)
    await client.on_message(msg)
    router.process_detailed.assert_awaited_once()
    assert router.process_detailed.call_args.kwargs["discord_user_id"] == 7
    assert router.process_detailed.call_args.kwargs["role_ids"].role_ids == frozenset(
        {10}
    )


async def test_dm_message_authorizes_via_role_mapping(hass: HomeAssistant, monkeypatch):
    router = _router(hass, role_map={10: "ha-role"}, respond_dms=True)
    router.process_detailed = AsyncMock(
        return_value=SimpleNamespace(speech="Done in DM.", continue_conversation=False)
    )
    guild = _guild(
        guild_id=55,
        fetch=AsyncMock(return_value=_member(7, [10], positions={10: 5})),
    )
    with patch("discord.Client.__init__", return_value=None):
        client = DiscordAssistClient(
            hass=hass, router=router, status_signal="test_signal"
        )
    monkeypatch.setattr(
        type(client), "user", property(lambda self: SimpleNamespace(id=999))
    )
    monkeypatch.setattr(type(client), "guilds", property(lambda self: [guild]))
    dm = FakeDMChannel(id=444)
    author = SimpleNamespace(id=7, bot=False, display_name="Alice")
    msg = dm.receive_message("turn on the light", author=author)
    await client.on_message(msg)
    router.process_detailed.assert_awaited_once()
    assert router.process_detailed.call_args.kwargs["discord_user_id"] == 7
    assert router.process_detailed.call_args.kwargs["role_ids"].role_ids == frozenset(
        {10}
    )


async def test_dm_cross_guild_role_positions_do_not_compete(hass: HomeAssistant):
    """Role positions from different guilds must not be compared in DMs."""
    resolver = RoleResolver()
    guild_a = _guild(
        guild_id=101,
        fetch=AsyncMock(return_value=_member(7, [10], positions={10: 1})),
    )
    guild_b = _guild(
        guild_id=202,
        fetch=AsyncMock(return_value=_member(7, [20], positions={20: 99})),
    )
    resolution = await resolver.resolve(
        author=SimpleNamespace(id=7), guild=None, guilds=[guild_a, guild_b]
    )
    assert len(resolution.guild_role_positions) == 2

    conflicting = _router(hass, role_map={10: "ha-a", 20: "ha-b"})
    assert conflicting.ha_user_for(7, role_ids=resolution) is None

    agreeing = _router(hass, role_map={10: "ha-same", 20: "ha-same"})
    assert agreeing.ha_user_for(7, role_ids=resolution) == "ha-same"

    # Unmapped roles in another guild do not interfere with the mapped guild.
    single_mapped = _router(hass, role_map={10: "ha-a"})
    assert single_mapped.ha_user_for(7, role_ids=resolution) == "ha-a"


async def test_dm_partial_guild_failure_fails_closed(hass: HomeAssistant):
    """If any guild lookup fails in a DM, role-based identity fails closed."""
    resolver = RoleResolver()
    ok_guild = _guild(
        guild_id=101,
        fetch=AsyncMock(return_value=_member(7, [10], positions={10: 5})),
    )
    failing_guild = _guild(
        guild_id=202,
        fetch=AsyncMock(side_effect=RuntimeError("discord down")),
    )
    resolution = await resolver.resolve(
        author=SimpleNamespace(id=7), guild=None, guilds=[ok_guild, failing_guild]
    )
    assert resolution.resolved is False
    assert resolution.role_ids == frozenset()
    assert resolution.guild_role_positions == ()

    router = _router(hass, role_map={10: "ha-a"})
    assert router.ha_user_for(7, role_ids=resolution) is None
    # Defense-in-depth: even if partial roles were supplied with resolved=False.
    partial = RoleResolution.from_guild_roles([[(10, 5)]], resolved=False)
    assert router.ha_user_for(7, role_ids=partial) is None


async def test_setup_entry_clears_role_resolution_issue(
    hass: HomeAssistant, enable_custom_integrations, setup_core_components
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="botid-1",
        data={"token": "tok", "bot_id": "botid-1"},
        options={CONF_ROLE_MAP: {"10": "ha-role"}},
    )
    entry.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(ISSUE_ROLE_RESOLUTION, entry.entry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_ROLE_RESOLUTION,
    )
    fake_client = MagicMock()
    fake_client.login = AsyncMock()
    fake_client.connect = AsyncMock()
    fake_client.close = AsyncMock()
    fake_client.is_closed = MagicMock(return_value=True)
    with patch(
        "custom_components.discord_assist.DiscordAssistClient",
        return_value=fake_client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, entry.entry_id)
        )
        is None
    )
    # Role-only entry must not raise no_authorized_users.
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, issue_id("no_authorized_users", entry.entry_id)
        )
        is None
    )
