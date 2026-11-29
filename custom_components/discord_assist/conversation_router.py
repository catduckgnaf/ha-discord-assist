"""Decision logic + HA conversation-agent dispatch for the Discord bot."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.components.conversation import ConversationResult, async_converse
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.intent import IntentResponseErrorCode, IntentResponseType
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AGENT_ID,
    CONF_AGENT_MAP_CHANNEL,
    CONF_AGENT_MAP_USER,
    CONF_AGENT_TIMEOUT,
    CONF_ALLOWLIST,
    CONF_CHANNEL_IDLE_MINUTES,
    CONF_CHANNELS,
    CONF_CLARIFY_BUTTONS_HEURISTIC,
    CONF_CONVERSATION_SCOPE,
    CONF_EVENT_EXCLUDE_TEXT,
    CONF_FALLBACK_USER,
    CONF_IDLE_MINUTES,
    CONF_LANGUAGE,
    CONF_PREFER_LOCAL,
    CONF_RATE_LIMIT_BURST,
    CONF_RATE_LIMIT_PER_MINUTE,
    CONF_RESPOND_DMS,
    CONF_RESPOND_MENTIONS,
    CONF_ROLE_MAP,
    CONF_ROOM_MAP,
    CONF_SPEAKER_CONTEXT,
    CONF_TIMER_MENTION,
    CONF_USER_MAP,
    CONVERSATION_SCOPE_USER,
    CONVERSATION_SCOPES,
    DEFAULT_AGENT_TIMEOUT,
    DEFAULT_CLARIFY_BUTTONS_HEURISTIC,
    DEFAULT_CONVERSATION_SCOPE,
    DEFAULT_EVENT_EXCLUDE_TEXT,
    DEFAULT_IDLE_MINUTES,
    DEFAULT_PREFER_LOCAL,
    DEFAULT_RATE_LIMIT_BURST,
    DEFAULT_RATE_LIMIT_PER_MINUTE,
    DEFAULT_RESPOND_DMS,
    DEFAULT_RESPOND_MENTIONS,
    DEFAULT_SPEAKER_CONTEXT,
    DEFAULT_TIMER_MENTION,
    DOMAIN,
    ISSUE_ROLE_RESOLUTION,
    LOCAL_AGENT_ID,
    issue_id,
)
from .conversation_cache import (
    ConversationCache,
    RateLimitDecision,
    RateLimiter,
    TurnLocks,
)
from .notes import NotesStore
from .roles import RoleResolution, RoleResolver
from .snapshot import SnapshotResult, fetch_snapshot
from .timers import TimerOrigin, TimerTracker

_LOGGER = logging.getLogger(__name__)

# Local intent results that mean "I did not understand", so the LLM may try.
# Anything else (including a failed action) is final: retrying with the LLM
# could run the action twice.
_FALL_BACK_ON = frozenset(
    {IntentResponseErrorCode.NO_INTENT_MATCH, IntentResponseErrorCode.NO_VALID_TARGETS}
)
_MAX_NAME_LENGTH = 64


class AgentTimeout(Exception):
    """The conversation agent did not answer in time."""


class RateLimited(Exception):
    """A request was refused by the per-user rate limit before the agent ran.

    ``should_notify`` is True only for the first refusal in a throttle
    window: the bot sends one "Slow down" reply for that refusal and
    stays silent for the rest.
    """

    def __init__(self, should_notify: bool = False) -> None:
        super().__init__("Rate limit exceeded")
        self.should_notify = should_notify


@dataclass(frozen=True)
class MessageContext:
    """Where a message came from, beyond who sent it."""

    display_name: str | None = None
    channel_name: str | None = None
    channel_id: int | None = None
    parent_id: int | None = None


def _coerce_int_set(values, field_name):
    """Coerce an iterable to a set of ints, logging and skipping non-numeric values."""
    result = set()
    for value in values:
        try:
            result.add(int(value))
        except TypeError, ValueError:
            _LOGGER.warning("Ignoring non-numeric %s value: %r", field_name, value)
    return result


def _coerce_int_keys(mapping, field_name) -> dict[int, str]:
    result: dict[int, str] = {}
    for key, value in (mapping or {}).items():
        try:
            result[int(key)] = value
        except TypeError, ValueError:
            _LOGGER.warning("Ignoring non-numeric %s key: %r", field_name, key)
    return result


def _coerce_int_map(mapping, field_name) -> dict[int, int]:
    """Coerce a mapping to int keys and positive int values, skipping bad ones."""
    result: dict[int, int] = {}
    for key, value in (mapping or {}).items():
        try:
            channel_id = int(key)
            minutes = int(value)
        except TypeError, ValueError:
            _LOGGER.warning("Ignoring non-numeric %s entry: %r", field_name, key)
            continue
        if minutes <= 0:
            _LOGGER.warning("Ignoring non-positive %s entry: %r", field_name, key)
            continue
        result[channel_id] = minutes
    return result


def is_reset_command(text: str) -> bool:
    """True only when the whole message is the word "reset" (any case).

    The text has already had the bot's own mention stripped. A message that
    merely contains the word, like "please reset the lights", is an ordinary
    message for the agent, not a command.
    """
    return text.strip().casefold() == "reset"


def _coerce_int_option(opts, key: str, default: int) -> int:
    try:
        return int(opts.get(key, default))
    except TypeError, ValueError:
        _LOGGER.warning("Ignoring non-numeric %s value: %r", key, opts.get(key))
        return default


def _clean_name(value: str | None) -> str | None:
    """Discord names are user-controlled: one line, no control chars, capped."""
    if not value:
        return None
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return cleaned[:_MAX_NAME_LENGTH] or None


def make_conversation_key(
    *,
    is_dm: bool,
    channel_id: int,
    author_id: int,
    agent_id: str | None = None,
    scope: str = DEFAULT_CONVERSATION_SCOPE,
) -> str:
    """One conversation per DM (by user) or per channel, per agent.

    DMs are always per user. In a channel the scope decides: "channel"
    (the default) shares one conversation per channel, "user" gives each
    author their own conversation in the channel. The agent segment
    matters too: a conversation_id belongs to the agent that created it,
    so switching agents must never reuse another agent's id. Without an
    agent the key is the plain location key.
    """
    if is_dm:
        base = f"dm:{author_id}"
    elif scope == CONVERSATION_SCOPE_USER:
        base = f"channel:{channel_id}:user:{author_id}"
    else:
        base = f"channel:{channel_id}"
    return f"{base}:agent:{agent_id}" if agent_id else base


def resolve_ha_user_id(
    user_map: dict[int, str], fallback_user: str | None, discord_user_id: int
) -> str | None:
    """Mapped HA user, else fallback HA user, else None (no identity)."""
    return user_map.get(discord_user_id) or fallback_user


def _speech(result: ConversationResult) -> str:
    speech = result.response.speech or {}
    return (speech.get("plain") or {}).get("speech") or ""


@dataclass(frozen=True)
class DetailedReply:
    """A reply plus the conversation signal ``process()`` drops."""

    speech: str
    continue_conversation: bool = False


def _details(result: ConversationResult) -> DetailedReply:
    return DetailedReply(
        speech=_speech(result),
        continue_conversation=bool(getattr(result, "continue_conversation", False)),
    )


def _local_needs_fallback(result: ConversationResult) -> bool:
    response = result.response
    return (
        getattr(response, "response_type", None) == IntentResponseType.ERROR
        and getattr(response, "error_code", None) in _FALL_BACK_ON
    )


@dataclass
class ConversationRouter:
    """Filters Discord messages and dispatches them to an HA conversation agent."""

    hass: HomeAssistant
    agent_id: str | None
    language: str | None
    channels: set[int]
    respond_dms: bool
    respond_mentions: bool
    allowlist: set[int]
    user_map: dict[int, str]
    fallback_user: str | None
    cache: ConversationCache
    room_map: dict[int, str] = field(default_factory=dict)
    channel_idle_minutes: dict[int, int] = field(default_factory=dict)
    agent_map_user: dict[int, str] = field(default_factory=dict)
    agent_map_channel: dict[int, str] = field(default_factory=dict)
    role_map: dict[int, str] = field(default_factory=dict)
    entry_id: str | None = None
    role_resolver: RoleResolver = field(default_factory=RoleResolver)
    speaker_context: bool = DEFAULT_SPEAKER_CONTEXT
    prefer_local: bool = DEFAULT_PREFER_LOCAL
    agent_timeout: float = DEFAULT_AGENT_TIMEOUT
    conversation_scope: str = DEFAULT_CONVERSATION_SCOPE
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    rate_limit_burst: int = DEFAULT_RATE_LIMIT_BURST
    rate_limiter: RateLimiter | None = None
    turns: TurnLocks = field(default_factory=TurnLocks)
    clarify_buttons_heuristic: bool = DEFAULT_CLARIFY_BUTTONS_HEURISTIC
    # The integration's own per-entry device. Channels that are not mapped
    # to a room pass this device so Assist timer intents work there (it has
    # the registered timer handler); room-mapped channels keep their room
    # device, so room preference still applies in those channels.
    integration_device_id: str | None = None
    timer_mention: bool = DEFAULT_TIMER_MENTION
    timer_tracker: TimerTracker | None = None
    notes_store: NotesStore | None = None
    config_entry_id: str | None = None
    event_exclude_text: bool = DEFAULT_EVENT_EXCLUDE_TEXT
    # None means "not yet synced with the issue registry since setup/reload".
    _role_issue_reported: bool | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.rate_limiter is None:
            self.rate_limiter = RateLimiter(
                self.rate_limit_per_minute, self.rate_limit_burst
            )

    @property
    def has_authorized_users(self) -> bool:
        """Whether anyone at all can talk to the bot with this configuration."""
        return (
            bool(self.user_map)
            or any(bool(v) for v in self.role_map.values())
            or (bool(self.allowlist) and self.fallback_user is not None)
        )

    @property
    def role_mapping_configured(self) -> bool:
        """Whether any Discord role is mapped to an HA user in the options."""
        return bool(self.role_map)

    def _pick_role_user_in_guild(
        self, pairs: tuple[tuple[int, int], ...]
    ) -> tuple[bool, str | None]:
        """Resolve ``role_map`` within one guild (highest wins, ties fail closed)."""
        matched = [
            (rid, pos, ha_user)
            for rid, pos in pairs
            if (ha_user := self.role_map.get(rid))
        ]
        if not matched:
            return False, None
        max_pos = max(pos for _, pos, _ in matched)
        top_users = {ha_user for _, pos, ha_user in matched if pos == max_pos}
        if len(top_users) > 1:
            _LOGGER.warning(
                "Refusing request: user has tied mapped Discord roles at position "
                "%s pointing to different Home Assistant users",
                max_pos,
            )
            return True, None
        return True, next(iter(top_users))

    def _role_ha_user(
        self, role_ids: Iterable[int] | RoleResolution | None
    ) -> tuple[bool, str | None]:
        """Resolve ``role_map`` for ``role_ids``, returning ``(matched, ha_user)``.

        Within one guild, the highest Discord role position wins (ties fail
        closed). Across multiple guilds (e.g. DMs), role positions belong to
        separate guild hierarchies so they are not compared across guilds: if
        all guilds with mapped roles agree on one HA user, that user wins; if
        different guilds resolve to different HA users, fail closed.
        """
        if not role_ids or not self.role_map:
            return False, None
        if isinstance(role_ids, RoleResolution):
            if not role_ids.resolved:
                return True, None
            if role_ids.guild_role_positions:
                guild_groups = role_ids.guild_role_positions
            else:
                flat = role_ids.role_positions or tuple(
                    (rid, 0) for rid in role_ids.role_ids
                )
                guild_groups = (flat,) if flat else ()
        else:
            guild_groups = (tuple((rid, 0) for rid in role_ids),)

        resolved_users: set[str] = set()
        saw_match = False
        for pairs in guild_groups:
            matched, ha_user = self._pick_role_user_in_guild(pairs)
            if not matched:
                continue
            saw_match = True
            if ha_user is None:
                return True, None
            resolved_users.add(ha_user)
        if not saw_match:
            return False, None
        if len(resolved_users) > 1:
            _LOGGER.warning(
                "Refusing DM request: user has mapped Discord roles across multiple "
                "guilds pointing to different Home Assistant users"
            )
            return True, None
        return True, next(iter(resolved_users))

    def ha_user_for(
        self,
        discord_user_id: int,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> str | None:
        """HA user a Discord user acts as, or None if they may not use the bot.

        Fails closed: a Discord user must be mapped or allowlisted, and must
        resolve to a real HA user. Nobody ever gets an identity-less Context,
        which Home Assistant treats as unrestricted.

        Resolution order: an explicit user mapping beats a role mapping
        (``role_ids`` from :meth:`role_resolution_for`), which beats the
        allowlist-plus-fallback path.
        """
        if discord_user_id in self.user_map:
            return resolve_ha_user_id(
                self.user_map, self.fallback_user, discord_user_id
            )
        matched_role, role_user = self._role_ha_user(role_ids)
        if matched_role:
            return role_user
        if discord_user_id not in self.allowlist:
            return None
        return resolve_ha_user_id(self.user_map, self.fallback_user, discord_user_id)

    async def reset_conversation(self, conversation_key: str) -> None:
        """Forget the cached conversation id for a key (the `reset` command).

        The next message for this key passes no conversation id, so the agent
        starts a new conversation. Taken under the key's turn lock, so an
        in-flight turn cannot write the old id back after the reset.
        """
        async with self.turns.hold(conversation_key):
            self.cache.reset(conversation_key)

    def idle_ttl_for(
        self, channel_id: int | None, parent_id: int | None = None
    ) -> timedelta | None:
        """Per-channel idle override for a channel (threads inherit), if any."""
        for candidate in (channel_id, parent_id):
            if candidate is not None and candidate in self.channel_idle_minutes:
                return timedelta(minutes=self.channel_idle_minutes[candidate])
        return None

    async def role_resolution_for(
        self,
        *,
        author: Any,
        guild: Any,
        guilds: Iterable[Any] | None = None,
    ) -> RoleResolution:
        """Resolve member roles and maintain the role-resolution repair issue."""
        if not self.role_mapping_configured:
            if self._role_issue_reported is not False:
                self._set_role_issue(False)
            return RoleResolution(role_ids=frozenset(), resolved=True)
        resolution = await self.role_resolver.resolve(
            author=author, guild=guild, guilds=guilds
        )
        if resolution.resolved:
            if self._role_issue_reported is not False:
                self._set_role_issue(False)
        else:
            _LOGGER.warning(
                "Role mapping is configured but roles could not be resolved "
                "for Discord user %s; role-based mapping will not apply",
                author.id,
            )
            self._set_role_issue(True)
        return resolution

    async def role_ids_for(
        self,
        *,
        author: Any,
        guild: Any,
        guilds: Iterable[Any] | None = None,
    ) -> frozenset[int]:
        """Role ids for a message author, resolved per the #37 decision."""
        resolution = await self.role_resolution_for(
            author=author, guild=guild, guilds=guilds
        )
        return resolution.role_ids

    def _set_role_issue(self, active: bool) -> None:
        """Raise or clear this entry's role-resolution repair issue."""
        if self.entry_id is None:
            self._role_issue_reported = active
            return
        if active:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id(ISSUE_ROLE_RESOLUTION, self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_ROLE_RESOLUTION,
            )
        else:
            ir.async_delete_issue(
                self.hass, DOMAIN, issue_id(ISSUE_ROLE_RESOLUTION, self.entry_id)
            )
        self._role_issue_reported = active

    def device_for(self, channel_id: int | None, parent_id: int | None) -> str | None:
        """Device a channel's requests are sent as.

        A room-mapped channel (or a thread in one) uses its room device.
        Anything else falls back to the integration's own device, which is
        what makes Assist timers work in unmapped channels and DMs.
        """
        if channel_id in self.room_map:
            return self.room_map[channel_id]
        if parent_id is not None and parent_id in self.room_map:
            return self.room_map[parent_id]
        return self.integration_device_id

    def agent_for(
        self,
        discord_user_id: int,
        channel_id: int | None = None,
        parent_id: int | None = None,
    ) -> str | None:
        """Conversation agent for a message: user, then channel, then default.

        A thread inherits its parent channel's agent, the same way it
        inherits the parent's room and listening setting. This is the single
        resolution point: permissions phase A (issue #12) should reuse it
        for its per-profile agent instead of duplicating the precedence.
        """
        if discord_user_id in self.agent_map_user:
            return self.agent_map_user[discord_user_id]
        if channel_id in self.agent_map_channel:
            return self.agent_map_channel[channel_id]
        if parent_id is not None:
            return self.agent_map_channel.get(parent_id, self.agent_id)
        return self.agent_id

    def should_respond(
        self,
        *,
        is_dm: bool,
        was_mentioned: bool,
        channel_id: int,
        author_id: int,
        parent_id: int | None = None,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> bool:
        if self.ha_user_for(author_id, role_ids=role_ids) is None:
            return False
        if is_dm:
            return self.respond_dms
        # A thread inherits its parent channel's listening setting.
        if channel_id in self.channels or parent_id in self.channels:
            return True
        if was_mentioned:
            return self.respond_mentions
        return False

    def conversation_key(
        self,
        *,
        is_dm: bool,
        channel_id: int,
        author_id: int,
        parent_id: int | None = None,
    ) -> str:
        """The conversation key for one request, carrying its resolved agent.

        Every entry point (messages, interactions) builds its key here, so
        the key always names the agent ``process`` will actually use and
        follows the configured conversation scope.
        """
        return make_conversation_key(
            is_dm=is_dm,
            channel_id=channel_id,
            author_id=author_id,
            agent_id=self.agent_for(author_id, channel_id, parent_id),
            scope=self.conversation_scope,
        )

    def check_rate_limit(self, discord_user_id: int) -> RateLimitDecision:
        """Consume one rate-limit token for a Discord user.

        Testable at router level: the decision says whether the request
        may proceed and, when it may not, whether this refusal is the
        one that should get a "Slow down" notice.
        """
        assert self.rate_limiter is not None  # set in __post_init__
        return self.rate_limiter.check(str(discord_user_id))

    async def process(
        self,
        *,
        text: str,
        discord_user_id: int,
        conversation_key: str,
        where: MessageContext | None = None,
        rate_checked: bool = False,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> str:
        """Run one authorized turn and return only its speech."""
        detailed = await self.process_detailed(
            text=text,
            discord_user_id=discord_user_id,
            conversation_key=conversation_key,
            where=where,
            rate_checked=rate_checked,
            role_ids=role_ids,
        )
        return detailed.speech

    async def process_detailed(
        self,
        *,
        text: str,
        discord_user_id: int,
        conversation_key: str,
        where: MessageContext | None = None,
        rate_checked: bool = False,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> DetailedReply:
        """Run one authorized turn through the conversation agent.

        ``rate_checked`` is True when the caller already consumed this
        request's rate-limit token (the message path throttles before it
        starts typing); otherwise the limit is enforced here.
        """
        ha_user_id = self.ha_user_for(discord_user_id, role_ids=role_ids)
        if ha_user_id is None:
            raise PermissionError(f"Discord user {discord_user_id} is not authorized")
        if not rate_checked:
            decision = self.check_rate_limit(discord_user_id)
            if not decision.allowed:
                raise RateLimited(decision.should_notify)
        where = where or MessageContext()
        context = Context(user_id=ha_user_id)
        device_id = self.device_for(where.channel_id, where.parent_id)
        agent_id = self.agent_for(discord_user_id, where.channel_id, where.parent_id)

        # While this request is in flight, a timer started on the
        # integration device belongs to this channel and user; the timer
        # handler correlates it through the tracker (see timers.py).
        tracking = nullcontext()
        if (
            self.timer_tracker is not None
            and device_id is not None
            and device_id == self.integration_device_id
            and where.channel_id is not None
        ):
            tracking = self.timer_tracker.track_request(
                TimerOrigin(
                    channel_id=where.channel_id, discord_user_id=discord_user_id
                )
            )

        # The origin is set only once this turn holds its lock, so a queued
        # message cannot claim the running turn's timer.
        async with self.turns.hold(conversation_key), tracking:
            try:
                async with asyncio.timeout(self.agent_timeout):
                    return await self._converse(
                        text,
                        conversation_key,
                        context,
                        device_id,
                        where,
                        agent_id,
                        discord_user_id=discord_user_id,
                    )
            except TimeoutError as err:
                raise AgentTimeout from err

    async def process_snapshot(
        self,
        *,
        query: str,
        discord_user_id: int,
        exact_only: bool = False,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> SnapshotResult:
        """Fetch a camera snapshot for an authorized Discord user.

        Deterministic and agent-free: the conversation agent is never
        called, and the only image that can come back is one fetched here
        for an exposed camera the mapped HA user may read. Fails closed
        exactly like process(): no HA user, no snapshot.
        """
        ha_user_id = self.ha_user_for(discord_user_id, role_ids=role_ids)
        if ha_user_id is None:
            raise PermissionError(f"Discord user {discord_user_id} is not authorized")
        user = await self.hass.auth.async_get_user(ha_user_id)
        if user is None:
            raise PermissionError(f"Home Assistant user {ha_user_id} does not exist")
        return await fetch_snapshot(self.hass, user, query, exact_only=exact_only)

    async def _converse(
        self,
        text: str,
        conversation_key: str,
        context: Context,
        device_id: str | None,
        where: MessageContext,
        agent_id: str | None,
        *,
        discord_user_id: int | None = None,
    ) -> DetailedReply:
        # Prefer-local applies on top of the resolved agent: the local agent
        # is tried first unless the resolved agent already is the local one.
        if self.prefer_local and agent_id != LOCAL_AGENT_ID:
            # No conversation_id: the local agent is stateless here, and the
            # LLM's history is left alone.
            local = await async_converse(
                self.hass,
                text,
                None,
                context,
                language=self.language,
                agent_id=LOCAL_AGENT_ID,
                device_id=device_id,
            )
            if not _local_needs_fallback(local):
                return _details(local)

        # Standing preferences are deliberately NOT coupled to the
        # speaker_context switch: that switch controls the speaker/channel/
        # time facts, while notes are the speaker's own saved preferences.
        # Notes still inject when speaker context is off, after it when on.
        parts: list[str] = []
        if self.speaker_context:
            parts.append(await self._speaker_prompt(context.user_id, device_id, where))
        notes_prompt = await self._notes_prompt(discord_user_id, where)
        if notes_prompt:
            parts.append(notes_prompt)
        extra = "\n".join(parts) if parts else None
        result = await async_converse(
            self.hass,
            text,
            self.cache.get(
                conversation_key,
                ttl=self.idle_ttl_for(where.channel_id, where.parent_id),
            ),
            context,
            language=self.language,
            agent_id=agent_id,
            device_id=device_id,
            extra_system_prompt=extra,
        )
        self.cache.set(conversation_key, result.conversation_id)
        return _details(result)

    async def _speaker_prompt(
        self, ha_user_id: str | None, device_id: str | None, where: MessageContext
    ) -> str:
        """Who is talking, from where, and when. Plain facts, no instructions."""
        lines = ["This request came from Discord."]
        speaker = _clean_name(where.display_name)
        ha_name = None
        if ha_user_id:
            user = await self.hass.auth.async_get_user(ha_user_id)
            ha_name = _clean_name(user.name) if user else None
        if speaker and ha_name:
            lines.append(f"Speaker: {speaker} (Home Assistant user {ha_name}).")
        elif speaker or ha_name:
            lines.append(f"Speaker: {speaker or ha_name}.")
        channel = _clean_name(where.channel_name)
        lines.append(f"Channel: #{channel}." if channel else "Channel: direct message.")
        area = self._area_name(device_id)
        if area:
            lines.append(
                f"The speaker is in the {area}. Requests that name no room or "
                f"device refer to the {area}."
            )
        lines.append(f"Local time: {dt_util.now().strftime('%A %Y-%m-%d %H:%M')}.")
        return "\n".join(lines)

    async def _notes_prompt(
        self, discord_user_id: int | None, where: MessageContext
    ) -> str | None:
        """Only the speaker's own standing preferences, as a bullet list.

        Notes are keyed by Discord user id, never by Home Assistant user, so
        two Discord users who act as the same HA user never see each other's
        notes. They are user-supplied prompt text, not permissions.
        """
        if self.notes_store is None or discord_user_id is None:
            return None
        notes = await self.notes_store.async_notes_for(discord_user_id)
        if not notes:
            return None
        speaker = _clean_name(where.display_name) or "the speaker"
        lines = [f"Standing preferences from {speaker}:"]
        lines.extend(f"- {note}" for note in notes)
        return "\n".join(lines)

    def _area_name(self, device_id: str | None) -> str | None:
        if not device_id:
            return None
        device = dr.async_get(self.hass).async_get(device_id)
        if device is None or device.area_id is None:
            return None
        area = ar.async_get(self.hass).async_get_area(device.area_id)
        return area.name if area else None

    @classmethod
    def from_entry(
        cls,
        hass: HomeAssistant,
        entry: ConfigEntry,
        notes_store: NotesStore | None = None,
    ) -> ConversationRouter:
        opts = entry.options
        channel_idle = _coerce_int_map(
            opts.get(CONF_CHANNEL_IDLE_MINUTES), "channel idle minutes"
        )
        scope = opts.get(CONF_CONVERSATION_SCOPE, DEFAULT_CONVERSATION_SCOPE)
        if scope not in CONVERSATION_SCOPES:
            _LOGGER.warning(
                "Ignoring unknown conversation scope %r; using %r",
                scope,
                DEFAULT_CONVERSATION_SCOPE,
            )
            scope = DEFAULT_CONVERSATION_SCOPE
        return cls(
            hass=hass,
            agent_id=opts.get(CONF_AGENT_ID),
            language=opts.get(CONF_LANGUAGE) or None,
            channels=_coerce_int_set(opts.get(CONF_CHANNELS, []), "channel"),
            respond_dms=opts.get(CONF_RESPOND_DMS, DEFAULT_RESPOND_DMS),
            respond_mentions=opts.get(CONF_RESPOND_MENTIONS, DEFAULT_RESPOND_MENTIONS),
            allowlist=_coerce_int_set(opts.get(CONF_ALLOWLIST, []), "allowlist id"),
            user_map=_coerce_int_keys(opts.get(CONF_USER_MAP), "Discord user id"),
            fallback_user=opts.get(CONF_FALLBACK_USER) or None,
            cache=ConversationCache(
                timedelta(minutes=opts.get(CONF_IDLE_MINUTES, DEFAULT_IDLE_MINUTES)),
            ),
            room_map=_coerce_int_keys(opts.get(CONF_ROOM_MAP), "room channel id"),
            channel_idle_minutes=channel_idle,
            agent_map_user=_coerce_int_keys(
                opts.get(CONF_AGENT_MAP_USER), "agent Discord user id"
            ),
            agent_map_channel=_coerce_int_keys(
                opts.get(CONF_AGENT_MAP_CHANNEL), "agent channel id"
            ),
            role_map=_coerce_int_keys(opts.get(CONF_ROLE_MAP), "Discord role id"),
            entry_id=getattr(entry, "entry_id", None),
            speaker_context=opts.get(CONF_SPEAKER_CONTEXT, DEFAULT_SPEAKER_CONTEXT),
            prefer_local=opts.get(CONF_PREFER_LOCAL, DEFAULT_PREFER_LOCAL),
            agent_timeout=float(opts.get(CONF_AGENT_TIMEOUT, DEFAULT_AGENT_TIMEOUT)),
            timer_mention=opts.get(CONF_TIMER_MENTION, DEFAULT_TIMER_MENTION),
            conversation_scope=scope,
            config_entry_id=getattr(entry, "entry_id", None),
            event_exclude_text=bool(
                opts.get(CONF_EVENT_EXCLUDE_TEXT, DEFAULT_EVENT_EXCLUDE_TEXT)
            ),
            rate_limit_per_minute=_coerce_int_option(
                opts, CONF_RATE_LIMIT_PER_MINUTE, DEFAULT_RATE_LIMIT_PER_MINUTE
            ),
            rate_limit_burst=_coerce_int_option(
                opts, CONF_RATE_LIMIT_BURST, DEFAULT_RATE_LIMIT_BURST
            ),
            notes_store=notes_store,
            clarify_buttons_heuristic=bool(
                opts.get(
                    CONF_CLARIFY_BUTTONS_HEURISTIC, DEFAULT_CLARIFY_BUTTONS_HEURISTIC
                )
            ),
        )
