"""Decision logic + HA conversation-agent dispatch for the Discord bot."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import time as dt_time
from datetime import timedelta
from typing import Any

from homeassistant.components.conversation import ConversationResult, async_converse
from homeassistant.components.logbook import async_log_entry as logbook_async_log_entry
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
    CONF_PROFILE_ROLE_MAP,
    CONF_PROFILE_USER_MAP,
    CONF_PROFILES,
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
    EVENT_REQUEST,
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


def _parse_hhmm(value: str) -> dt_time | None:
    try:
        hour, minute = (int(part) for part in value.strip().split(":", 1))
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return dt_time(hour, minute)


def parse_quiet_hours(value: str | None) -> tuple[dt_time, dt_time] | None:
    """Parse a "21:00-07:00" quiet-hours window, or None if unset/invalid."""
    if not value:
        return None
    parts = str(value).split("-", 1)
    if len(parts) != 2:
        _LOGGER.warning("Ignoring invalid quiet_hours value: %r", value)
        return None
    start, end = _parse_hhmm(parts[0]), _parse_hhmm(parts[1])
    if start is None or end is None:
        _LOGGER.warning("Ignoring invalid quiet_hours value: %r", value)
        return None
    return (start, end)


@dataclass(frozen=True)
class Profile:
    """An access profile: who a Discord user acts as and where/when.

    Phase A enforces identity (``ha_user``), gatekeeping (``channels``,
    ``dms``, ``quiet_hours``, ``rate_limit``) and agent choice (``agent``).
    ``areas``, ``domains`` and ``confirm`` are stored now but only enforced
    in phases B and C (scoped tools and approval buttons); nothing in this
    phase reads them.

    A profile with ``ha_user`` set to None is a deny profile: anyone mapped
    to it is ignored, and a deny mapping beats any allow mapping.
    """

    name: str
    ha_user: str | None = None
    channels: frozenset[int] = frozenset()
    dms: bool = True
    quiet_hours: str | None = None
    rate_limit: int | None = None
    agent: str | None = None
    areas: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    confirm: tuple[str, ...] = ()

    @property
    def is_deny(self) -> bool:
        """A profile with no HA user denies access."""
        return self.ha_user is None

    def in_quiet_hours(self, at: dt_time) -> bool:
        """Whether a local time of day falls in the quiet window.

        The window may wrap past midnight ("21:00-07:00").
        """
        window = parse_quiet_hours(self.quiet_hours)
        if window is None:
            return False
        start, end = window
        if start <= end:
            return start <= at < end
        return at >= start or at < end


def _parse_profile_rate_limit(value: Any, name: str) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except ValueError:
        pass
    except TypeError:
        pass
    _LOGGER.warning("Ignoring invalid rate_limit for profile %s", name)
    return None


def _profile_from_dict(name: str, data: Mapping) -> Profile:
    rate_limit = _parse_profile_rate_limit(data.get("rate_limit"), name)
    return Profile(
        name=str(name),
        ha_user=data.get("ha_user") or None,
        channels=frozenset(
            _coerce_int_set(data.get("channels") or [], "profile channel")
        ),
        dms=bool(data.get("dms", True)),
        quiet_hours=data.get("quiet_hours") or None,
        rate_limit=rate_limit,
        agent=data.get("agent") or None,
        areas=tuple(str(v) for v in (data.get("areas") or [])),
        domains=tuple(str(v) for v in (data.get("domains") or [])),
        confirm=tuple(str(v) for v in (data.get("confirm") or [])),
    )


def profiles_from_options(raw) -> dict[str, Profile]:
    """Build Profile objects from the stored ``profiles`` option."""
    profiles: dict[str, Profile] = {}
    for name, data in (raw or {}).items():
        if isinstance(data, Mapping):
            profiles[str(name)] = _profile_from_dict(str(name), data)
        else:
            _LOGGER.warning("Ignoring non-mapping profile: %r", name)
    return profiles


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


# Sentinel deny profile used when deny-role mappings exist and role lookup failed.
_UNRESOLVED_DENY_PROFILE = Profile(name="deny", ha_user=None)


@dataclass(frozen=True)
class ResolvedRequest:
    """Resolved identity, profile, target agent/device, and conversation key."""

    profile: Profile | None
    ha_user_id: str | None
    agent_id: str | None
    device_id: str | None
    conversation_key: str | None
    role_resolution_failed: bool = False


@dataclass(frozen=True)
class GateResult:
    """Outcome of running the single router gate on a request."""

    allowed: bool
    resolved: ResolvedRequest
    reason: str | None = None
    should_notify: bool = False
    audited: bool = False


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
    profiles: dict[str, Profile] = field(default_factory=dict)
    profile_user_map: dict[int, str] = field(default_factory=dict)
    profile_role_map: dict[int, str] = field(default_factory=dict)
    _rate_windows: dict[int, list[float]] = field(
        default_factory=dict, repr=False, compare=False
    )
    # None means "not yet synced with the issue registry since setup/reload".
    _role_issue_reported: bool | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.rate_limiter is None:
            self.rate_limiter = RateLimiter(
                self.rate_limit_per_minute, self.rate_limit_burst
            )
        if self.role_map:
            self.profiles = dict(self.profiles)
            self.profile_role_map = dict(self.profile_role_map)
            for role_id, ha_user in self.role_map.items():
                if role_id not in self.profile_role_map and ha_user:
                    pname = f"_role_{ha_user}"
                    self.profiles.setdefault(
                        pname,
                        Profile(name=pname, ha_user=ha_user, dms=self.respond_dms),
                    )
                    self.profile_role_map[role_id] = pname

    @property
    def has_authorized_users(self) -> bool:
        """Whether anyone at all can talk to the bot with this configuration."""
        if bool(self.user_map) or (
            bool(self.allowlist) and self.fallback_user is not None
        ):
            return True
        assigned = list(self.profile_user_map.values()) + list(
            self.profile_role_map.values()
        )
        return any(
            (profile := self.profiles.get(name)) is not None
            and not profile.is_deny
            and bool(profile.ha_user)
            for name in assigned
        )

    @property
    def role_mapping_configured(self) -> bool:
        """Whether any Discord role is mapped to a profile in the options."""
        return bool(self.profile_role_map)

    @property
    def has_deny_role_mappings(self) -> bool:
        """Whether any role mapping points to a deny profile."""
        return any(
            (profile := self.profiles.get(name)) is not None and profile.is_deny
            for name in self.profile_role_map.values()
        )

    def _legacy_profile(self, discord_user_id: int) -> Profile | None:
        """Implicit default profile synthesized from the legacy options.

        Entries with only ``user_map`` / ``allowlist`` / ``fallback_ha_user``
        behave exactly as before profiles existed: the profile carries the
        resolved HA user and no per-profile restrictions (empty channels
        means the global channel and mention rules apply, and ``dms``
        mirrors the global respond-to-DMs setting).
        """
        if (
            discord_user_id not in self.user_map
            and discord_user_id not in self.allowlist
        ):
            return None
        ha_user = resolve_ha_user_id(self.user_map, self.fallback_user, discord_user_id)
        if ha_user is None:
            return None
        return Profile(name="default", ha_user=ha_user, dms=self.respond_dms)

    @staticmethod
    def _unpack_roles(
        role_ids: Iterable[int] | RoleResolution | None,
        *,
        is_dm: bool | None,
        has_deny_roles: bool,
    ) -> tuple[
        tuple[tuple[tuple[int, int], ...], ...],
        tuple[tuple[int, int], ...],
        bool,
    ]:
        """Return ``(guild_groups, flat_pairs, verified)`` for ``role_ids``."""
        if isinstance(role_ids, RoleResolution):
            if not role_ids.resolved:
                return (), (), False
            flat = role_ids.role_positions or tuple(
                (rid, 0) for rid in role_ids.role_ids
            )
            groups = role_ids.guild_role_positions or ((flat,) if flat else ())
            return groups, flat, True
        if role_ids is None:
            return (), (), not (bool(is_dm) and has_deny_roles)
        pairs = tuple((int(rid), 0) for rid in role_ids)
        # In a DM, an empty list without RoleResolution did not verify guild roles.
        if bool(is_dm) and has_deny_roles and not pairs:
            return (), (), False
        return ((pairs,) if pairs else ()), pairs, True

    def _pick_profile_in_guild(
        self, pairs: tuple[tuple[int, int], ...]
    ) -> tuple[bool, Profile | None]:
        """Pick the highest-positioned mapped role profile within one guild."""
        matched: list[tuple[int, str, Profile]] = []
        saw_mapping = False
        for role_id, pos in pairs:
            name = self.profile_role_map.get(role_id)
            if name is None:
                continue
            saw_mapping = True
            profile = self.profiles.get(name)
            if profile is not None:
                matched.append((pos, name, profile))
        if not matched:
            return saw_mapping, None
        max_pos = max(pos for pos, _, _ in matched)
        top_names = {name for pos, name, _ in matched if pos == max_pos}
        if len(top_names) > 1:
            _LOGGER.warning(
                "Refusing request: user has tied mapped Discord roles at position "
                "%s pointing to different profiles (%s)",
                max_pos,
                ", ".join(sorted(top_names)),
            )
            return True, None
        chosen_name = next(iter(top_names))
        return True, self.profiles[chosen_name]

    def _role_profile(
        self, guild_groups: tuple[tuple[tuple[int, int], ...], ...]
    ) -> tuple[bool, Profile | None]:
        """Resolve role mappings respecting per-guild position boundaries."""
        resolved_names: set[str] = set()
        saw_mapping = False
        for pairs in guild_groups:
            matched, profile = self._pick_profile_in_guild(pairs)
            if not matched:
                continue
            saw_mapping = True
            if profile is None:
                return True, None
            resolved_names.add(profile.name)
        if not saw_mapping:
            return False, None
        if len(resolved_names) > 1:
            _LOGGER.warning(
                "Refusing DM request: user has mapped Discord roles across multiple "
                "guilds pointing to different profiles (%s)",
                ", ".join(sorted(resolved_names)),
            )
            return True, None
        chosen_name = next(iter(resolved_names))
        return True, self.profiles[chosen_name]

    def profile_for(
        self,
        discord_user_id: int,
        role_ids: Iterable[int] | RoleResolution | None = None,
        *,
        is_dm: bool | None = None,
    ) -> Profile | None:
        """Profile a Discord user gets, or None if they may not use the bot.

        Assignment precedence:
        1. Deny beats allow, from either ``profile_user_map`` or
           ``profile_role_map``. When any role maps to a deny profile and
           member roles could not be verified, fail closed with deny.
        2. User mapping beats role mapping (including legacy ``user_map``).
        3. Role mapping (highest Discord role position wins per guild; conflicting
           ties within a guild or across guilds fail closed).
        4. Legacy ``allowlist`` + ``fallback_ha_user``.
        """
        guild_groups, pairs, roles_verified = self._unpack_roles(
            role_ids, is_dm=is_dm, has_deny_roles=self.has_deny_role_mappings
        )
        user_name = self.profile_user_map.get(discord_user_id)
        role_names = [
            self.profile_role_map[role_id]
            for role_id, _ in pairs
            if role_id in self.profile_role_map
        ]
        # Deny beats allow, from either kind of mapping.
        for name in [user_name, *role_names]:
            if name is not None:
                profile = self.profiles.get(name)
                if profile is not None and profile.is_deny:
                    return profile
        if self.has_deny_role_mappings and not roles_verified:
            return _UNRESOLVED_DENY_PROFILE
        if user_name is not None:
            # A user mapping beats role mappings, even a dangling one.
            return self.profiles.get(user_name)
        if discord_user_id in self.user_map:
            return self._legacy_profile(discord_user_id)
        if not roles_verified and self.profile_role_map:
            return None
        matched_role, role_profile = self._role_profile(guild_groups)
        if matched_role:
            return role_profile
        return self._legacy_profile(discord_user_id)

    def ha_user_for(
        self,
        discord_user_id: int,
        role_ids: Iterable[int] | RoleResolution | None = None,
        *,
        is_dm: bool | None = None,
    ) -> str | None:
        """HA user a Discord user acts as, or None if they may not use the bot.

        Kept for existing callers; the decision now goes through
        ``profile_for``. Fails closed: nobody ever gets an identity-less
        Context, which Home Assistant treats as unrestricted.
        """
        profile = self.profile_for(discord_user_id, role_ids, is_dm=is_dm)
        if profile is None or profile.is_deny:
            return None
        return profile.ha_user

    def _local_time(self) -> dt_time:
        """Current local time of day (split out so tests can pin it)."""
        return dt_util.now().time()

    def _rate_limit_exceeded(self, profile: Profile, discord_user_id: int) -> bool:
        """Whether the user is over the profile's per-minute rate limit."""
        if not profile.rate_limit:
            return False
        window = self._rate_windows.get(discord_user_id, [])
        cutoff = time.monotonic() - 60
        return len([stamp for stamp in window if stamp > cutoff]) >= profile.rate_limit

    def _record_rate_use(self, profile: Profile, discord_user_id: int) -> None:
        if not profile.rate_limit:
            return
        now = time.monotonic()
        window = [
            stamp
            for stamp in self._rate_windows.get(discord_user_id, [])
            if stamp > now - 60
        ]
        window.append(now)
        self._rate_windows[discord_user_id] = window

    def _audit(
        self,
        *,
        discord_user_id: int,
        profile: Profile | None,
        where: MessageContext,
        agent_id: str | None,
        outcome: str,
        context: Context | None,
    ) -> None:
        """Fire the audit event and, with a Context, write a logbook entry."""
        hass = self.hass
        if hass is None or not hasattr(hass, "bus"):
            return
        profile_name = profile.name if profile is not None else None
        try:
            hass.bus.async_fire(
                EVENT_REQUEST,
                {
                    "discord_user_id": discord_user_id,
                    "profile": profile_name,
                    "channel_id": where.channel_id,
                    "agent_id": agent_id,
                    "outcome": outcome,
                },
                context=context,
            )
            if context is not None:
                logbook_async_log_entry(
                    hass,
                    "Discord Assist",
                    f"Discord user {discord_user_id} (profile {profile_name}) "
                    f"in channel {where.channel_id}: {outcome}",
                    domain=DOMAIN,
                    context=context,
                )
        except Exception:  # noqa: BLE001 - audit must never break a request
            _LOGGER.exception("Failed to write Discord Assist audit entry")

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
        *,
        profile: Profile | None = None,
    ) -> str | None:
        """Conversation agent for a message: user, profile, channel, then default.

        A thread inherits its parent channel's agent, the same way it
        inherits the parent's room and listening setting.
        """
        if discord_user_id in self.agent_map_user:
            return self.agent_map_user[discord_user_id]
        if profile is not None and profile.agent:
            return profile.agent
        if channel_id in self.agent_map_channel:
            return self.agent_map_channel[channel_id]
        if parent_id is not None:
            return self.agent_map_channel.get(parent_id, self.agent_id)
        return self.agent_id

    def resolve(
        self,
        *,
        discord_user_id: int,
        channel_id: int | None = None,
        parent_id: int | None = None,
        is_dm: bool | None = None,
        role_ids: Iterable[int] | RoleResolution | None = None,
        profile: Profile | None = None,
    ) -> ResolvedRequest:
        """Resolve profile, HA user, agent, device, and conversation key together."""
        if profile is None:
            profile = self.profile_for(discord_user_id, role_ids, is_dm=is_dm)
        role_failed = (
            isinstance(role_ids, RoleResolution)
            and not role_ids.resolved
            and self.has_deny_role_mappings
        )
        ha_user_id = None if (profile is None or profile.is_deny) else profile.ha_user
        agent_id = self.agent_for(
            discord_user_id, channel_id, parent_id, profile=profile
        )
        device_id = self.device_for(channel_id, parent_id)
        key = (
            make_conversation_key(
                is_dm=bool(is_dm),
                channel_id=channel_id or 0,
                author_id=discord_user_id,
                agent_id=agent_id,
                scope=self.conversation_scope,
            )
            if (channel_id is not None or is_dm is not None)
            else None
        )
        return ResolvedRequest(
            profile=profile,
            ha_user_id=ha_user_id,
            agent_id=agent_id,
            device_id=device_id,
            conversation_key=key,
            role_resolution_failed=role_failed,
        )

    def gate(
        self,
        *,
        discord_user_id: int,
        channel_id: int | None = None,
        parent_id: int | None = None,
        is_dm: bool | None = None,
        was_mentioned: bool = False,
        role_ids: Iterable[int] | RoleResolution | None = None,
        where: MessageContext | None = None,
        check_listening: bool = True,
        consume_rate: bool = False,
        rate_checked: bool = False,
        audit_blocked: bool = False,
    ) -> GateResult:
        """Single gate path for messages, commands, and slash commands."""
        where = where or MessageContext(channel_id=channel_id, parent_id=parent_id)
        if check_listening and not is_dm:
            listened = (
                (channel_id is not None and channel_id in self.channels)
                or (parent_id is not None and parent_id in self.channels)
                or (was_mentioned and self.respond_mentions)
            )
            if not listened:
                empty = ResolvedRequest(
                    profile=None,
                    ha_user_id=None,
                    agent_id=self.agent_id,
                    device_id=self.device_for(channel_id, parent_id),
                    conversation_key=None,
                )
                return GateResult(allowed=False, resolved=empty, reason="not_listened")

        resolved = self.resolve(
            discord_user_id=discord_user_id,
            channel_id=channel_id,
            parent_id=parent_id,
            is_dm=is_dm,
            role_ids=role_ids,
        )
        profile = resolved.profile
        if profile is None:
            if audit_blocked and not check_listening:
                self._audit(
                    discord_user_id=discord_user_id,
                    profile=None,
                    where=where,
                    agent_id=resolved.agent_id,
                    outcome="denied",
                    context=None,
                )
                return GateResult(
                    allowed=False, resolved=resolved, reason="denied", audited=True
                )
            return GateResult(allowed=False, resolved=resolved, reason="denied")

        if profile.is_deny or resolved.ha_user_id is None:
            if audit_blocked:
                self._audit(
                    discord_user_id=discord_user_id,
                    profile=profile,
                    where=where,
                    agent_id=resolved.agent_id,
                    outcome="denied",
                    context=None,
                )
                return GateResult(
                    allowed=False, resolved=resolved, reason="denied", audited=True
                )
            return GateResult(allowed=False, resolved=resolved, reason="denied")

        context = Context(user_id=resolved.ha_user_id)
        blocked = self._blocked_reason(profile, discord_user_id, where, is_dm)
        if blocked is not None:
            if audit_blocked:
                self._audit(
                    discord_user_id=discord_user_id,
                    profile=profile,
                    where=where,
                    agent_id=resolved.agent_id,
                    outcome=blocked,
                    context=context,
                )
            return GateResult(
                allowed=False,
                resolved=resolved,
                reason=blocked,
                audited=audit_blocked,
            )

        if consume_rate and not rate_checked:
            decision = self.check_rate_limit(discord_user_id)
            if not decision.allowed:
                if audit_blocked:
                    self._audit(
                        discord_user_id=discord_user_id,
                        profile=profile,
                        where=where,
                        agent_id=resolved.agent_id,
                        outcome="rate_limit",
                        context=context,
                    )
                return GateResult(
                    allowed=False,
                    resolved=resolved,
                    reason="global_rate_limit",
                    should_notify=decision.should_notify,
                    audited=audit_blocked,
                )
            self._record_rate_use(profile, discord_user_id)

        return GateResult(allowed=True, resolved=resolved)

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
        return self.gate(
            discord_user_id=author_id,
            channel_id=channel_id,
            parent_id=parent_id,
            is_dm=is_dm,
            was_mentioned=was_mentioned,
            role_ids=role_ids,
            check_listening=True,
            consume_rate=False,
            audit_blocked=False,
        ).allowed

    def conversation_key(
        self,
        *,
        is_dm: bool,
        channel_id: int,
        author_id: int,
        parent_id: int | None = None,
        role_ids: Iterable[int] | RoleResolution | None = None,
    ) -> str:
        """The conversation key for one request, carrying its resolved agent.

        Every entry point (messages, interactions) builds its key here, so
        the key always names the agent ``process`` will actually use and
        follows the configured conversation scope.
        """
        profile = (
            self.profile_for(author_id, role_ids, is_dm=is_dm)
            if role_ids is not None
            else None
        )
        agent_id = (
            self.agent_for(author_id, channel_id, parent_id, profile=profile)
            if profile is not None and profile.agent
            else self.agent_for(author_id, channel_id, parent_id)
        )
        return make_conversation_key(
            is_dm=is_dm,
            channel_id=channel_id,
            author_id=author_id,
            agent_id=agent_id,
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
        is_dm: bool | None = None,
    ) -> str:
        """Run one authorized turn and return only its speech."""
        detailed = await self.process_detailed(
            text=text,
            discord_user_id=discord_user_id,
            conversation_key=conversation_key,
            where=where,
            rate_checked=rate_checked,
            role_ids=role_ids,
            is_dm=is_dm,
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
        is_dm: bool | None = None,
    ) -> DetailedReply:
        """Run one authorized turn through the conversation agent.

        ``rate_checked`` is True when the caller already consumed this
        request's rate-limit token (the message path throttles before it
        starts typing); otherwise the limit is enforced here.
        """
        where = where or MessageContext()
        gate_res = self.gate(
            discord_user_id=discord_user_id,
            channel_id=where.channel_id,
            parent_id=where.parent_id,
            is_dm=is_dm,
            role_ids=role_ids,
            where=where,
            check_listening=False,
            consume_rate=True,
            rate_checked=rate_checked,
            audit_blocked=True,
        )
        resolved = gate_res.resolved
        if not gate_res.allowed:
            if gate_res.reason == "global_rate_limit":
                raise RateLimited(gate_res.should_notify)
            profile_name = resolved.profile.name if resolved.profile else "none"
            raise PermissionError(
                f"Discord user {discord_user_id} blocked by profile "
                f"{profile_name}: {gate_res.reason}"
            )
        profile = resolved.profile
        assert profile is not None and resolved.ha_user_id is not None
        context = Context(user_id=resolved.ha_user_id)
        device_id = resolved.device_id
        agent_id = resolved.agent_id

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
                    reply = await self._converse(
                        text,
                        conversation_key,
                        context,
                        device_id,
                        where,
                        agent_id,
                        discord_user_id=discord_user_id,
                    )
            except TimeoutError as err:
                self._audit(
                    discord_user_id=discord_user_id,
                    profile=profile,
                    where=where,
                    agent_id=agent_id,
                    outcome="timeout",
                    context=context,
                )
                raise AgentTimeout from err
            except Exception:
                self._audit(
                    discord_user_id=discord_user_id,
                    profile=profile,
                    where=where,
                    agent_id=agent_id,
                    outcome="error",
                    context=context,
                )
                raise
        self._audit(
            discord_user_id=discord_user_id,
            profile=profile,
            where=where,
            agent_id=agent_id,
            outcome="answered",
            context=context,
        )
        return reply

    def _blocked_reason(
        self,
        profile: Profile,
        discord_user_id: int,
        where: MessageContext,
        is_dm: bool | None,
    ) -> str | None:
        """Gatekeeping outcome blocking this request, or None to allow it.

        Every check here runs before any agent call.
        """
        if (is_dm is True or is_dm is None) and not (self.respond_dms and profile.dms):
            return "dms_disabled"
        if (
            not is_dm
            and profile.channels
            and (
                where.channel_id is None
                or (
                    where.channel_id not in profile.channels
                    and where.parent_id not in profile.channels
                )
            )
        ):
            return "channel_not_allowed"
        if profile.in_quiet_hours(self._local_time()):
            return "quiet_hours"
        if self._rate_limit_exceeded(profile, discord_user_id):
            return "rate_limit"
        return None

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
        agent_id: str | None = None,
        *,
        discord_user_id: int | None = None,
    ) -> DetailedReply:
        # Prefer-local applies on top of the resolved agent: the local agent
        # is tried first unless the resolved agent already is the local one.
        agent_id = agent_id or self.agent_id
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
            profiles=profiles_from_options(opts.get(CONF_PROFILES)),
            profile_user_map=_coerce_int_keys(
                opts.get(CONF_PROFILE_USER_MAP), "profile Discord user id"
            ),
            profile_role_map=_coerce_int_keys(
                opts.get(CONF_PROFILE_ROLE_MAP), "profile Discord role id"
            ),
        )
