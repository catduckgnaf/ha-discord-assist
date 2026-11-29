"""Reading a Discord member's roles without the Server Members intent.

Decision (docs/ROADMAP.md, issue #37): role-based mapping does NOT require
the privileged Server Members intent. Roles come from, in order:

1. The member payload on the message itself (``message.author.roles`` when
   the author is a guild member). No extra call.
2. ``guild.fetch_member(user_id)`` on demand, cached briefly per guild and
   user, for when the payload carries no roles (plain ``User`` author, or a
   partial member without a role list).

Resolution fails closed: any error means "no roles", never an exception and
never a guess. ``RoleResolution.resolved`` is False only when roles could
not be determined for a request, which signals the router to raise the
role-resolution repair issue and refuse when deny-role mappings exist.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

ROLE_CACHE_TTL = timedelta(minutes=5)


def _ordered_positions(
    role_positions: Iterable[tuple[int, int]] | Iterable[int],
) -> tuple[tuple[int, int], ...]:
    """Normalize ``(role_id, position)`` pairs ordered highest position first."""
    positions: dict[int, int] = {}
    for item in role_positions:
        if isinstance(item, tuple):
            role_id, pos = int(item[0]), int(item[1])
        else:
            role_id, pos = int(item), 0
        positions[role_id] = max(positions.get(role_id, pos), pos)
    return tuple(sorted(positions.items(), key=lambda pair: (-pair[1], pair[0])))


@dataclass(frozen=True)
class RoleResolution:
    """Outcome of one role lookup, keeping guild boundaries and positions."""

    role_ids: frozenset[int]
    # False when a lookup failed so roles could not be determined reliably.
    resolved: bool
    # ``(role_id, position)`` pairs sorted highest Discord role position first.
    role_positions: tuple[tuple[int, int], ...] = ()
    # Per-guild ``(role_id, position)`` tuples so callers do not compare
    # position numbers across unrelated guilds (for example in DMs).
    guild_role_positions: tuple[tuple[tuple[int, int], ...], ...] = ()

    @classmethod
    def from_roles(
        cls,
        role_positions: Iterable[tuple[int, int]] | Iterable[int],
        *,
        resolved: bool,
    ) -> RoleResolution:
        """Build a single-guild resolution from ``(role_id, position)`` pairs or ids."""
        ordered = _ordered_positions(role_positions)
        return cls(
            role_ids=frozenset(rid for rid, _ in ordered),
            resolved=resolved,
            role_positions=ordered,
            guild_role_positions=(ordered,) if ordered else (),
        )

    @classmethod
    def from_guild_roles(
        cls,
        guild_roles: Iterable[Iterable[tuple[int, int]]],
        *,
        resolved: bool,
    ) -> RoleResolution:
        """Build a multi-guild resolution preserving per-guild boundaries."""
        groups: list[tuple[tuple[int, int], ...]] = []
        merged: dict[int, int] = {}
        for roles in guild_roles:
            ordered = _ordered_positions(roles)
            if not ordered:
                continue
            groups.append(ordered)
            for rid, pos in ordered:
                merged[rid] = max(merged.get(rid, pos), pos)
        flat = tuple(sorted(merged.items(), key=lambda pair: (-pair[1], pair[0])))
        return cls(
            role_ids=frozenset(merged),
            resolved=resolved,
            role_positions=flat,
            guild_role_positions=tuple(groups),
        )

    def position_of(self, role_id: int) -> int:
        """Discord hierarchy position for ``role_id`` (0 if unknown)."""
        for rid, pos in self.role_positions:
            if rid == role_id:
                return pos
        return 0


def _role_position(role: Any) -> int:
    pos = getattr(role, "position", 0)
    if isinstance(pos, int) and not isinstance(pos, bool):
        return pos
    return 0


def _payload_roles(author: Any) -> tuple[tuple[int, int], ...] | None:
    """Role ``(id, position)`` pairs from ``author.roles``, or None if absent.

    A discord.Member built from the MESSAGE_CREATE payload exposes ``roles``;
    a plain discord.User has no such attribute, and a partial member may
    carry None. Both mean "not on the payload", not "no roles".
    """
    roles = getattr(author, "roles", None)
    if roles is None:
        return None
    return tuple((role.id, _role_position(role)) for role in roles)


@dataclass
class RoleResolver:
    """Resolves member role ids, payload first, REST fetch as fallback."""

    ttl: timedelta = ROLE_CACHE_TTL
    _cache: dict[tuple[int, int], tuple[float, tuple[tuple[int, int], ...]]] = field(
        default_factory=dict
    )

    async def _resolve_in_guild(
        self, author_id: int, guild: Any
    ) -> tuple[tuple[tuple[int, int], ...], bool]:
        """Resolve one user's roles in a single guild (cached REST fallback)."""
        key = (guild.id, author_id)
        cached = self._cache.get(key)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1], True

        # Check the guild's member cache before hitting REST.
        get_member = getattr(guild, "get_member", None)
        if callable(get_member):
            cached_member = get_member(author_id)
            if cached_member is not None:
                member_roles = _payload_roles(cached_member)
                if member_roles is not None:
                    self._cache[key] = (
                        time.monotonic() + self.ttl.total_seconds(),
                        member_roles,
                    )
                    return member_roles, True

        try:
            member = await guild.fetch_member(author_id)
        except Exception as err:  # noqa: BLE001 - any Discord failure fails closed
            # A 404 NotFound means the user simply is not a member of this
            # guild, not a role-resolution failure.
            status = getattr(err, "status", None)
            if status == 404:
                self._cache[key] = (
                    time.monotonic() + self.ttl.total_seconds(),
                    (),
                )
                return (), True
            _LOGGER.warning(
                "Could not fetch member %s in guild %s to read their roles",
                author_id,
                guild.id,
                exc_info=True,
            )
            return (), False
        role_pairs = _payload_roles(member) or ()
        self._cache[key] = (time.monotonic() + self.ttl.total_seconds(), role_pairs)
        return role_pairs, True

    async def resolve(
        self,
        *,
        author: Any,
        guild: Any,
        guilds: Iterable[Any] | None = None,
    ) -> RoleResolution:
        """Role ids for a message author; see the module docstring for order.

        For DMs (``guild is None``), when ``guilds`` is provided, member roles
        are gathered across those guilds so role-based deny rules cannot be
        bypassed in DMs. When ``guilds`` is omitted, DMs carry no roles.
        """
        payload = _payload_roles(author)
        if payload is not None:
            return RoleResolution.from_roles(payload, resolved=True)
        if guild is not None:
            role_pairs, ok = await self._resolve_in_guild(author.id, guild)
            return RoleResolution.from_roles(role_pairs, resolved=ok)

        if not guilds:
            # A DM with no guild context checked has no roles; nothing failed.
            return RoleResolution(role_ids=frozenset(), resolved=True)

        per_guild: list[tuple[tuple[int, int], ...]] = []
        for candidate_guild in guilds:
            role_pairs, ok = await self._resolve_in_guild(author.id, candidate_guild)
            if not ok:
                # Never return a partial cross-guild role set when any guild failed.
                return RoleResolution.from_guild_roles((), resolved=False)
            if role_pairs:
                per_guild.append(role_pairs)
        return RoleResolution.from_guild_roles(per_guild, resolved=True)
