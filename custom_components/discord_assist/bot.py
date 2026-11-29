"""discord.py gateway client that bridges Discord messages to the conversation agent."""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import secrets
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import discord
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .buttons import (
    ButtonHandler,
    ButtonOutcome,
    ButtonRecord,
    ButtonStore,
    parse_custom_id,
    retired_content,
)
from .clarify import ANSWER_ACTION, CLARIFY_ANSWERS, needs_clarify_buttons
from .const import (
    DEFAULT_PLACEHOLDER_DELAY,
    DOMAIN,
    EVENT_MESSAGE,
    ISSUE_DUPLICATE_TOKEN,
    issue_id,
)
from .conversation_router import (
    AgentTimeout,
    ConversationRouter,
    DetailedReply,
    MessageContext,
    RateLimited,
    is_reset_command,
)
from .notes import MAX_NOTES_PER_USER, NoteLimitError, parse_notes_command
from .recent_errors import RecentErrors
from .slash_commands import build_command_tree
from .snapshot import (
    SnapshotResult,
    parse_show_me_command,
    parse_snapshot_command,
)
from .text_utils import chunk_message, strip_self_mention

_LOGGER = logging.getLogger(__name__)

ERROR_REPLY = "Sorry, I hit an error talking to Home Assistant."
EMPTY_REPLY = "(no response)"
TIMEOUT_REPLY = "Sorry, Home Assistant took too long to answer. Try again?"
RESET_REPLY = "Started a fresh conversation."
ALREADY_HANDLED_REPLY = "Already handled."
NOT_ALLOWED_REPLY = "You are not allowed to use this button."
HANDLED_REPLY = "Handled."
BUTTON_ERROR_REPLY = "Sorry, that button hit an error."
RATE_LIMIT_REPLY = (
    "Slow down: you are sending requests too quickly. Please wait a bit and try again."
)
PLACEHOLDER_REPLY = "Working on it..."
UNAUTHORIZED_REPLY = "Sorry, you are not authorized to use this bot."

# Option names a text-bearing application command may use for its prompt.
_TEXT_OPTION_NAMES = ("text", "prompt", "query", "input", "message")


@asynccontextmanager
async def acknowledged(
    interaction: discord.Interaction,
    *,
    thinking: bool = False,
    ephemeral: bool = False,
) -> AsyncIterator[discord.Interaction]:
    """Acknowledge an interaction first, then let the handler work.

    Discord invalidates an interaction token if no initial response is
    sent within 3 seconds, while an Assist call routinely takes longer.
    Entering this context defers the interaction immediately, before any
    Home Assistant or agent work happens, so the token stays valid for
    its 15 minute lifetime and the handler can take as long as the agent
    timeout allows.

    Usage for future handlers (button dispatcher, slash commands)::

        async with acknowledged(interaction, thinking=True) as interaction:
            reply = await run_assist(...)
            await interaction.edit_original_response(content=reply)

    ``thinking=True`` asks Discord to show a thinking indicator and is
    the right choice for application commands; plain ``thinking=False``
    is a deferred message update for components, where the original
    message (including its buttons) stays in place until it is edited.
    ``ephemeral`` only takes effect for application commands, or when
    ``thinking`` is true.

    If the interaction was already responded to, ``defer()`` is skipped:
    ``InteractionResponse.is_done()`` guards against a second response
    raising ``InteractionResponded``.
    """
    if not interaction.response.is_done():
        await interaction.response.defer(thinking=thinking, ephemeral=ephemeral)
    yield interaction


def _option_value(options: Any) -> str | None:
    """First text prompt in application-command options, if any.

    Looks for a string option named like a prompt first, then falls back
    to the first string-valued option. Subcommand options nest one level,
    so recurse into option lists carried on an option itself.
    """
    if not isinstance(options, (list, tuple)):
        return None
    fallback: str | None = None
    for option in options:
        if not isinstance(option, Mapping):
            continue
        nested = _option_value(option.get("options"))
        if nested is not None:
            return nested
        value = option.get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        if option.get("name") in _TEXT_OPTION_NAMES:
            return value.strip()
        if fallback is None:
            fallback = value.strip()
    return fallback


def interaction_text(interaction: discord.Interaction) -> str | None:
    """Text prompt carried by an interaction, or None if it has none.

    Application commands carry their arguments in ``interaction.data``;
    component and modal interactions carry no free text here, so they
    return None and are left for their own dispatchers.
    """
    data = getattr(interaction, "data", None)
    if not isinstance(data, Mapping):
        return None
    return _option_value(data.get("options"))


# Discord typing indicators expire after about 10 seconds, so there is no
# point refreshing one for longer than that, however long the agent runs.
TYPING_CAP_SECONDS = 10.0
# discord.py's own typing loop re-sends every 5 seconds; mirror that.
TYPING_REFRESH_SECONDS = 5.0


async def _bounded_typing(channel: discord.abc.Messageable) -> None:
    """Trigger typing on ``channel``, refreshing it until the cap.

    Fire-and-forget helper: every error is logged at debug and ignored, so
    a typing failure can never affect the reply. Cancellation (when the
    answer is ready) stops the loop early.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TYPING_CAP_SECONDS
    while True:
        try:
            # The awaitable form of typing() sends a single trigger.
            await channel.typing()
        except Exception:  # noqa: BLE001 - typing is strictly best-effort
            _LOGGER.debug("Typing indicator failed", exc_info=True)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(TYPING_REFRESH_SECONDS, remaining))
        if loop.time() >= deadline:
            return


# How many of our own sent message ids to remember when telling our own
# messages apart from a foreign process using the same bot token. Bounded
# so a long-lived client does not grow without limit; chunked replies send
# only a handful of messages per turn, so this covers many turns.
MAX_TRACKED_SENT_MESSAGES = 1000


class DiscordAssistClient(discord.Client):
    """Listens for messages and routes them to the HA conversation agent."""

    def __init__(
        self,
        hass: HomeAssistant,
        router: ConversationRouter,
        status_signal: str,
        *,
        placeholder_delay: float = DEFAULT_PLACEHOLDER_DELAY,
        recent_errors: RecentErrors | None = None,
        entry_title: str | None = None,
        button_store: ButtonStore | None = None,
        button_handlers: dict[str, ButtonHandler] | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        # Agent output is untrusted text: never let it ping @everyone, roles,
        # or users.
        super().__init__(
            intents=intents, allowed_mentions=discord.AllowedMentions.none()
        )
        self.hass = hass
        self.router = router
        self.recent_errors = (
            recent_errors if recent_errors is not None else RecentErrors()
        )
        self.connected = False
        self._status_signal = status_signal
        self.placeholder_delay = float(placeholder_delay)
        self._entry_title = entry_title
        self._commands_synced = False
        self.button_store = button_store
        self._button_handlers: dict[str, ButtonHandler] = dict(button_handlers or {})
        self._button_handlers.setdefault(ANSWER_ACTION, self._answer_pressed)
        # The client owns its slash-command tree. Building it needs a fully
        # initialized discord.Client (http session and connection state), so
        # a failure here (for example a test double) leaves _tree unset and
        # the tree property builds it lazily on first real use.
        self._tree: discord.app_commands.CommandTree | None = None
        try:
            self._tree = build_command_tree(self)
        except Exception:  # noqa: BLE001 - slash commands must not break setup
            _LOGGER.debug("Command tree deferred until first use", exc_info=True)
        self._sent_message_ids: set[int] = set()
        self._sent_message_order: deque[int] = deque()
        self._sent_nonces: set[str] = set()
        self._sent_nonce_order: deque[str] = deque()
        self._duplicate_token_warned = False

    def record_sent_message(self, sent: Any) -> None:
        """Remember a message this process sent, by id.

        Every send path in this client goes through here (see
        ``send_to_channel``), so chunked replies are all recorded. An
        edit keeps the original message id, so an edited reply stays
        recorded, and any future interaction-response or webhook send
        must record its returned message here as well. That is what
        keeps our own messages from being mistaken for a second
        process running with the same bot token.
        """
        message_id = getattr(sent, "id", sent)
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            return
        if message_id in self._sent_message_ids:
            return
        self._sent_message_ids.add(message_id)
        self._sent_message_order.append(message_id)
        while len(self._sent_message_order) > MAX_TRACKED_SENT_MESSAGES:
            self._sent_message_ids.discard(self._sent_message_order.popleft())

    def _remember_nonce(self, nonce: str) -> None:
        self._sent_nonces.add(nonce)
        self._sent_nonce_order.append(nonce)
        while len(self._sent_nonce_order) > MAX_TRACKED_SENT_MESSAGES:
            self._sent_nonces.discard(self._sent_nonce_order.popleft())

    async def send_to_channel(self, channel: Any, content: str, **kwargs: Any) -> Any:
        """Send through the one central path and record the sent message.

        The gateway echo of our own message can reach ``on_message``
        before ``send()`` returns its id, so every send carries a nonce
        that is remembered first; Discord echoes it on MESSAGE_CREATE.
        """
        nonce = secrets.token_hex(8)
        self._remember_nonce(nonce)
        sent = await channel.send(content, nonce=nonce, **kwargs)
        self.record_sent_message(sent)
        return sent

    def _is_ours(self, message: discord.Message) -> bool:
        """Whether a message from our bot user came from this process.

        Interaction responses and webhook posts are authored by the bot
        user but never go through ``send_to_channel``; they are ours too.
        """
        if getattr(message, "id", None) in self._sent_message_ids:
            return True
        nonce = getattr(message, "nonce", None)
        if nonce is not None and str(nonce) in self._sent_nonces:
            return True
        return (
            getattr(message, "interaction_metadata", None) is not None
            or getattr(message, "webhook_id", None) is not None
        )

    def _is_own_user(self, message: discord.Message) -> bool:
        if self.user is None:
            return False
        if message.author == self.user:
            return True
        return getattr(message.author, "id", None) == self.user.id

    def _serves_channel(self, message: discord.Message) -> bool:
        """Whether this entry serves the channel a message arrived in.

        Mirrors the channel part of ``ConversationRouter.should_respond``
        without its author check (our own bot user is never an authorized
        Home Assistant user): DMs when DMs are answered, a configured
        channel, or a thread whose parent channel is configured.
        """
        if isinstance(message.channel, discord.DMChannel):
            respond_dms = getattr(self.router, "respond_dms", False)
            return respond_dms is True
        parent_id = (
            message.channel.parent_id
            if isinstance(message.channel, discord.Thread)
            else None
        )
        channels = getattr(self.router, "channels", None)
        try:
            if message.channel.id in channels:
                return True
            return parent_id is not None and parent_id in channels
        except TypeError:
            return False

    def _warn_duplicate_token(self) -> None:
        """Log once and raise the duplicate-token repair issue."""
        if self._duplicate_token_warned:
            return
        self._duplicate_token_warned = True
        _LOGGER.warning(
            "A message from this bot arrived that this process did not "
            "send; the bot token is probably used somewhere else (the "
            "Discord Conversation integration, a test bot, or Home "
            "Assistant's Discord notify integration). A second gateway "
            "client receives every message and actions may run twice"
        )
        entry_id = getattr(self.router, "config_entry_id", None)
        if entry_id is None or self.hass is None:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id(ISSUE_DUPLICATE_TOKEN, entry_id),
            is_fixable=False,
            # A REST-only sender (the notify integration) also trips this,
            # so the message signal is a warning; a loaded legacy entry
            # with the same token is raised as an error at setup.
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DUPLICATE_TOKEN,
            translation_placeholders={"entry_title": self._entry_title or ""},
        )

    async def async_send_action_message(
        self, channel: Any, content: str, buttons: Any = (), **send_kwargs: Any
    ) -> list[Any]:
        """Post a message with actionable buttons (see actions.py)."""
        from .actions import async_send_action_message

        return await async_send_action_message(
            self, channel, content, buttons, **send_kwargs
        )

    def register_button_handler(self, action: str, handler: ButtonHandler) -> None:
        """Register the coroutine run when a button with ``action`` is pressed."""
        self._button_handlers[action] = handler

    def _set_connected(self, connected: bool) -> None:
        if connected != self.connected:
            self.connected = connected
            async_dispatcher_send(self.hass, self._status_signal)

    @property
    def tree(self) -> discord.app_commands.CommandTree:
        """The slash-command tree owned by this client (built lazily)."""
        if self._tree is None:
            self._tree = build_command_tree(self)
        return self._tree

    async def _sync_slash_commands(self) -> None:
        """Copy the commands to each guild and sync per guild, once.

        Guild sync applies immediately, unlike global sync. ``on_ready``
        fires again after every full reconnect, so this only runs the first
        time; ``on_guild_join`` covers servers joined later. A failure for
        one guild must not stop the others, or the gateway connection.
        """
        if self._commands_synced:
            return
        self._commands_synced = True
        try:
            guilds = list(self.guilds)
        except Exception:  # noqa: BLE001 - no guild view, nothing to sync
            _LOGGER.debug("Cannot list guilds for command sync", exc_info=True)
            return
        for guild in guilds:
            await self._sync_guild(guild)

    async def _sync_guild(self, guild: discord.abc.Snowflake) -> None:
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        except Exception:  # noqa: BLE001 - one guild must not block others
            _LOGGER.warning(
                "Failed to sync slash commands to guild %s",
                getattr(guild, "id", guild),
                exc_info=True,
            )

    async def on_ready(self) -> None:
        self._set_connected(True)
        await self._sync_slash_commands()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._sync_guild(guild)

    async def on_resumed(self) -> None:
        self._set_connected(True)

    async def on_disconnect(self) -> None:
        self._set_connected(False)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Answer a text-bearing application command nothing else handles.

        Only application commands are handled here. Autocomplete cannot be
        deferred and must never reach the agent (it fires on every
        keystroke), and component and modal interactions belong to their
        own dispatchers. discord.py dispatches commands registered on the
        client's tree to the tree and then still fires this event, so those
        are skipped here too, or the agent would run twice.
        """
        interaction_type = getattr(interaction, "type", None)
        if interaction_type == discord.InteractionType.component:
            await self.dispatch_button(interaction)
            return
        if interaction_type != discord.InteractionType.application_command:
            return
        try:
            tree = self.tree
        except Exception:  # noqa: BLE001 - no tree, nothing registered on it
            tree = None
        data = getattr(interaction, "data", None)
        name = data.get("name") if isinstance(data, Mapping) else None
        if tree is not None and name and tree.get_command(name) is not None:
            return
        await self.answer_command(interaction)

    async def dispatch_button(self, interaction: discord.Interaction) -> None:
        """Dispatch a button press by its stateless custom_id.

        No View needs to be alive, so buttons keep working across restarts.
        Anything without our ``da:`` prefix belongs to another bot or feature
        and is ignored without acknowledging it.
        """
        data = getattr(interaction, "data", None) or {}
        custom_id = (
            data.get("custom_id")
            if isinstance(data, dict)
            else getattr(data, "custom_id", None)
        )
        parsed = parse_custom_id(custom_id)
        if parsed is None:
            return
        action, record_id = parsed

        # Acknowledge promptly (Discord allows about 3 seconds); the real
        # work and the visible result follow as a followup / message edit.
        await self._ack_interaction(interaction)

        if self.button_store is None:
            await self._respond_interaction(interaction, ALREADY_HANDLED_REPLY)
            return

        record = await self.button_store.peek(record_id)
        if record is None or record.action != action:
            await self._respond_interaction(interaction, ALREADY_HANDLED_REPLY)
            return

        # Authorization fails closed, and is checked before claiming so an
        # unauthorized press never consumes someone else's button.
        presser = getattr(interaction, "user", None)
        presser_id = getattr(presser, "id", None)
        scope = self._interaction_scope(interaction)
        is_dm = scope[0] if scope is not None else None
        roles = (
            await self._resolve_roles(presser, getattr(interaction, "guild", None))
            if presser is not None
            else None
        )
        authorized = (
            presser_id is not None
            and self._ha_user_for(presser_id, roles, is_dm=is_dm) is not None
            and record.allows(presser_id)
        )
        if not authorized:
            await self._respond_interaction(interaction, NOT_ALLOWED_REPLY)
            return

        # Single-use: whoever takes the record runs the action; everyone
        # else (second press, double-click race) gets "Already handled".
        taken = await self.button_store.take(record_id)
        if taken is None or taken.action != action:
            await self._respond_interaction(interaction, ALREADY_HANDLED_REPLY)
            return

        result: ButtonOutcome | str | None = None
        handler = self._button_handlers.get(action)
        if handler is not None:
            try:
                result = await handler(taken, interaction)
            except Exception:  # noqa: BLE001 - never let the gateway die
                # The record is already claimed: a failed press is not
                # retried, and its buttons are retired like any other.
                _LOGGER.exception("Button action %s failed", action)
                result = BUTTON_ERROR_REPLY
        if result is None:
            payload_text = taken.payload.get("response_text")
            result = payload_text if isinstance(payload_text, str) else HANDLED_REPLY
        outcome = (
            result
            if isinstance(result, ButtonOutcome)
            else ButtonOutcome(outcome=result, ephemeral=result)
        )
        if outcome.retire and not taken.multi_use:
            await self._retire_interaction_message(
                interaction, outcome.outcome, taken.payload.get("headline")
            )
        if outcome.ephemeral:
            await self._respond_interaction(interaction, outcome.ephemeral)

    async def _ack_interaction(self, interaction: discord.Interaction) -> None:
        try:
            response = getattr(interaction, "response", None)
            if response is None or response.is_done():
                return
            await response.defer(ephemeral=True)
        except Exception:  # noqa: BLE001 - ack is best-effort
            _LOGGER.debug("Failed to acknowledge interaction", exc_info=True)

    async def _respond_interaction(
        self, interaction: discord.Interaction, text: str
    ) -> None:
        """Send an ephemeral reply, via followup when already acknowledged."""
        try:
            response = getattr(interaction, "response", None)
            if response is not None and not response.is_done():
                await response.send_message(
                    text,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            followup = getattr(interaction, "followup", None)
            if followup is not None:
                await followup.send(
                    text,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception:  # noqa: BLE001 - a failed reply must not kill the bot
            _LOGGER.warning("Failed to reply to interaction", exc_info=True)

    async def _retire_interaction_message(
        self,
        interaction: discord.Interaction,
        outcome: str | None,
        headline: str | None = None,
    ) -> None:
        """Drop the message's buttons and append the outcome line.

        The original text (an alert, a question) stays; only the outcome is
        added under it.
        """
        try:
            message = getattr(interaction, "message", None)
            if message is not None and hasattr(message, "edit"):
                await message.edit(
                    content=retired_content(
                        getattr(message, "content", None), outcome, headline
                    ),
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception:  # noqa: BLE001 - editing is best-effort
            _LOGGER.debug("Failed to edit interaction message", exc_info=True)

    def _interaction_scope(
        self, interaction: discord.Interaction
    ) -> tuple[bool, int, int | None] | None:
        """``(is_dm, channel_id, parent_id)`` for an interaction, if known."""
        channel = getattr(interaction, "channel", None)
        channel_id = getattr(channel, "id", None) or getattr(
            interaction, "channel_id", None
        )
        if channel_id is None:
            return None
        is_dm = isinstance(channel, discord.DMChannel) or (
            getattr(interaction, "guild_id", None) is None
        )
        parent_id = channel.parent_id if isinstance(channel, discord.Thread) else None
        return is_dm, channel_id, parent_id

    def _client_guilds(self) -> list[Any]:
        """Guilds the client is connected to (empty if uninitialized in tests)."""
        try:
            return list(self.guilds)
        except Exception:  # noqa: BLE001 - uninitialized test client has no _connection
            return []

    async def _resolve_roles(self, author: Any, guild: Any) -> Any:
        """Resolve member roles when the router supports async role resolution."""
        resolve_fn = getattr(self.router, "role_resolution_for", None)
        if inspect.iscoroutinefunction(resolve_fn):
            guilds = self._client_guilds() if guild is None else None
            return await resolve_fn(author=author, guild=guild, guilds=guilds)
        return None

    def _has_real_gate(self) -> bool:
        """Whether the router exposes the unified resolve/gate contract."""
        return isinstance(self.router, ConversationRouter) or callable(
            getattr(type(self.router), "gate", None)
        )

    def _ha_user_for(
        self,
        discord_user_id: int,
        roles: Any = None,
        *,
        is_dm: bool | None = None,
    ) -> str | None:
        kwargs: dict[str, Any] = {}
        if roles is not None:
            kwargs["role_ids"] = roles
        if is_dm is not None and self._has_real_gate():
            kwargs["is_dm"] = is_dm
        return self.router.ha_user_for(discord_user_id, **kwargs)

    def _should_respond(
        self,
        *,
        is_dm: bool,
        was_mentioned: bool,
        channel_id: int,
        author_id: int,
        parent_id: int | None,
        roles: Any = None,
    ) -> bool:
        kwargs: dict[str, Any] = {
            "is_dm": is_dm,
            "was_mentioned": was_mentioned,
            "channel_id": channel_id,
            "author_id": author_id,
            "parent_id": parent_id,
        }
        if roles is not None:
            kwargs["role_ids"] = roles
        return self.router.should_respond(**kwargs)

    async def async_interaction_allowed(self, interaction: discord.Interaction) -> bool:
        """Async interaction gate that resolves member roles and audits blocks."""
        user = getattr(interaction, "user", None)
        scope = self._interaction_scope(interaction)
        if user is None or scope is None:
            return False
        roles = await self._resolve_roles(user, getattr(interaction, "guild", None))
        if self._has_real_gate():
            is_dm, channel_id, parent_id = scope
            channel = getattr(interaction, "channel", None)
            where = MessageContext(
                display_name=getattr(user, "display_name", None),
                channel_name=None if is_dm else getattr(channel, "name", None),
                channel_id=channel_id,
                parent_id=parent_id,
            )
            return self.router.gate(
                discord_user_id=user.id,
                channel_id=channel_id,
                parent_id=parent_id,
                is_dm=is_dm,
                was_mentioned=True,
                role_ids=roles,
                where=where,
                check_listening=True,
                consume_rate=False,
                audit_blocked=True,
            ).allowed
        return self.interaction_allowed(interaction, role_ids=roles)

    def interaction_allowed(
        self, interaction: discord.Interaction, *, role_ids: Any = None
    ) -> bool:
        """The message gate for an interaction: listening rules and identity.

        An explicit invocation is at least as intentional as a mention, so
        it counts as one; DMs follow the DM option and channels the channel
        list, exactly as messages do. Fails closed.
        """
        user = getattr(interaction, "user", None)
        scope = self._interaction_scope(interaction)
        if user is None or scope is None:
            return False
        is_dm, channel_id, parent_id = scope
        if not self._should_respond(
            is_dm=is_dm,
            was_mentioned=True,
            channel_id=channel_id,
            author_id=user.id,
            parent_id=parent_id,
            roles=role_ids,
        ):
            return False
        return self._ha_user_for(user.id, role_ids, is_dm=is_dm) is not None

    async def async_interaction_conversation_key(
        self, interaction: discord.Interaction
    ) -> str | None:
        """Conversation key for an interaction, carrying resolved profile agent."""
        scope = self._interaction_scope(interaction)
        if scope is None:
            return None
        is_dm, channel_id, parent_id = scope
        user = getattr(interaction, "user", None)
        roles = (
            await self._resolve_roles(user, getattr(interaction, "guild", None))
            if user is not None
            else None
        )
        if self._has_real_gate():
            return self.router.resolve(
                discord_user_id=interaction.user.id,
                channel_id=channel_id,
                parent_id=parent_id,
                is_dm=is_dm,
                role_ids=roles,
            ).conversation_key
        return self.router.conversation_key(
            is_dm=is_dm,
            channel_id=channel_id,
            author_id=interaction.user.id,
            parent_id=parent_id,
        )

    def interaction_conversation_key(
        self, interaction: discord.Interaction
    ) -> str | None:
        """The conversation key a command here shares with plain messages."""
        scope = self._interaction_scope(interaction)
        if scope is None:
            return None
        is_dm, channel_id, parent_id = scope
        return self.router.conversation_key(
            is_dm=is_dm,
            channel_id=channel_id,
            author_id=interaction.user.id,
            parent_id=parent_id,
        )

    async def refuse_interaction(self, interaction: discord.Interaction) -> None:
        """Refuse as the initial response, ephemerally, before any defer.

        After a non-ephemeral defer Discord ignores the ephemeral flag on
        the first followup, so the refusal must be the first response.
        """
        if interaction.response.is_done():
            return
        try:
            await interaction.response.send_message(UNAUTHORIZED_REPLY, ephemeral=True)
        except discord.HTTPException:
            _LOGGER.debug("Could not send an interaction refusal", exc_info=True)

    async def answer_command(
        self, interaction: discord.Interaction, text: str | None = None
    ) -> None:
        """Gate, acknowledge, then answer a text command through the router.

        Timeout and error outcomes edit the deferred response instead of
        leaving Discord showing a perpetual thinking indicator.
        """
        user = getattr(interaction, "user", None)
        roles = (
            await self._resolve_roles(user, getattr(interaction, "guild", None))
            if user is not None
            else None
        )
        allowed = (
            await self.async_interaction_allowed(interaction)
            if self._has_real_gate()
            else self.interaction_allowed(interaction, role_ids=roles)
        )
        if not allowed:
            await self.refuse_interaction(interaction)
            return
        async with acknowledged(interaction, thinking=True):
            try:
                await self.handle_interaction(interaction, text=text, roles=roles)
            except RateLimited as err:
                # The interaction is already deferred, so it needs an answer;
                # repeat refusals in the window get a bare one.
                await self._edit_interaction_reply(
                    interaction, RATE_LIMIT_REPLY if err.should_notify else "..."
                )
            except AgentTimeout:
                await self._edit_interaction_reply(interaction, TIMEOUT_REPLY)
            except Exception:  # noqa: BLE001 - never let the gateway die
                _LOGGER.exception("Interaction handling failed")
                await self._edit_interaction_reply(interaction, ERROR_REPLY)

    async def handle_interaction(
        self,
        interaction: discord.Interaction,
        *,
        text: str | None = None,
        roles: Any = None,
    ) -> None:
        """Handle an already-acknowledged interaction.

        Minimal real handler: a text-bearing application command is
        answered through the conversation router, exactly like a message,
        and the answer edits the original (deferred) response. Any other
        interaction is only acknowledged for now; the button dispatcher
        and the slash command tree replace or extend this dispatch when
        they land, reusing :func:`acknowledged` the same way.
        """
        if text is None:
            text = interaction_text(interaction)
        if text is None:
            _LOGGER.debug(
                "Acknowledged interaction %s with no text prompt; "
                "leaving it to a future dispatcher",
                getattr(interaction, "id", None),
            )
            return

        user = getattr(interaction, "user", None)
        channel = getattr(interaction, "channel", None)
        if user is None or channel is None:
            return
        channel_id = getattr(channel, "id", getattr(interaction, "channel_id", None))
        if channel_id is None:
            return

        if roles is None:
            roles = await self._resolve_roles(user, getattr(interaction, "guild", None))

        is_dm = isinstance(channel, discord.DMChannel) or (
            getattr(interaction, "guild_id", None) is None
        )
        parent_id = channel.parent_id if isinstance(channel, discord.Thread) else None
        where = MessageContext(
            display_name=getattr(user, "display_name", None),
            channel_name=None if is_dm else getattr(channel, "name", None),
            channel_id=channel_id,
            parent_id=parent_id,
        )
        if self._has_real_gate():
            gate_res = self.router.gate(
                discord_user_id=user.id,
                channel_id=channel_id,
                parent_id=parent_id,
                is_dm=is_dm,
                was_mentioned=True,
                role_ids=roles,
                where=where,
                check_listening=True,
                consume_rate=False,
                audit_blocked=True,
            )
            if not gate_res.allowed:
                await self._edit_interaction_reply(interaction, UNAUTHORIZED_REPLY)
                return
            key = gate_res.resolved.conversation_key or self.router.conversation_key(
                is_dm=is_dm,
                channel_id=channel_id,
                author_id=user.id,
                parent_id=parent_id,
            )
        else:
            # An explicit invocation is at least as intentional as a mention.
            if not self._should_respond(
                is_dm=is_dm,
                was_mentioned=True,
                channel_id=channel_id,
                author_id=user.id,
                parent_id=parent_id,
                roles=roles,
            ):
                await self._edit_interaction_reply(interaction, UNAUTHORIZED_REPLY)
                return
            key = self.router.conversation_key(
                is_dm=is_dm,
                channel_id=channel_id,
                author_id=user.id,
                parent_id=parent_id,
            )
        process_kwargs: dict[str, Any] = {
            "text": text,
            "discord_user_id": user.id,
            "conversation_key": key,
            "where": where,
        }
        if roles is not None:
            process_kwargs["role_ids"] = roles
        if self._has_real_gate():
            process_kwargs["is_dm"] = is_dm
        reply = await self.router.process(**process_kwargs)
        await self._edit_interaction_reply(interaction, reply or EMPTY_REPLY)

    async def _edit_interaction_reply(
        self, interaction: discord.Interaction, reply: str
    ) -> None:
        """Edit the deferred response with the answer, following up if long.

        The first chunk edits the original response; any remaining chunks
        go through the followup webhook. Agent output is untrusted, so
        every send pins ``AllowedMentions.none()``.
        """
        no_mentions = discord.AllowedMentions.none()
        for index, part in enumerate(chunk_message(reply)):
            try:
                if index == 0:
                    await interaction.edit_original_response(
                        content=part, allowed_mentions=no_mentions
                    )
                else:
                    await interaction.followup.send(part, allowed_mentions=no_mentions)
            except discord.HTTPException as err:
                self.recent_errors.record(err, source="interaction_reply")
                _LOGGER.warning("Failed to edit interaction response")
                break

    async def on_message(self, message: discord.Message) -> None:
        if self._is_own_user(message):
            # Our own messages are never answered. One we did not send
            # means another process is running with the same bot token.
            if self._is_ours(message):
                return
            if self._serves_channel(message):
                self._warn_duplicate_token()
            return
        if message.author.bot:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        parent_id = (
            message.channel.parent_id
            if isinstance(message.channel, discord.Thread)
            else None
        )
        was_mentioned = self.user in message.mentions
        text = strip_self_mention(message.content, self.user.id)
        roles = await self._resolve_roles(
            message.author, getattr(message, "guild", None)
        )
        where = MessageContext(
            display_name=getattr(message.author, "display_name", None),
            channel_name=None if is_dm else getattr(message.channel, "name", None),
            channel_id=message.channel.id,
            parent_id=parent_id,
        )
        if self._has_real_gate():
            gate_res = self.router.gate(
                discord_user_id=message.author.id,
                channel_id=message.channel.id,
                parent_id=parent_id,
                is_dm=is_dm,
                was_mentioned=was_mentioned,
                role_ids=roles,
                where=where,
                check_listening=True,
                consume_rate=False,
                audit_blocked=bool(text),
            )
            if not gate_res.allowed:
                return
            if not text:
                return
            key = gate_res.resolved.conversation_key or self.router.conversation_key(
                is_dm=is_dm,
                channel_id=message.channel.id,
                author_id=message.author.id,
                parent_id=parent_id,
            )
        else:
            if not self._should_respond(
                is_dm=is_dm,
                was_mentioned=was_mentioned,
                channel_id=message.channel.id,
                author_id=message.author.id,
                parent_id=parent_id,
                roles=roles,
            ):
                return
            if not text:
                return
            # The key carries the resolved agent: a conversation_id belongs to
            # the agent that created it, so a different agent must not reuse it.
            key = self.router.conversation_key(
                is_dm=is_dm,
                channel_id=message.channel.id,
                author_id=message.author.id,
                parent_id=parent_id,
            )
        if is_reset_command(text):
            # Only reachable by authorized users: gate above has
            # already turned everyone else away, like any other message.
            await self.router.reset_conversation(key)
            await self._send_reply(message, RESET_REPLY)
            return
        # Throttle before typing, the placeholder or any agent work, so a
        # refused request costs nothing: one "Slow down" notice per
        # throttle window, then silence.
        decision = self.router.check_rate_limit(message.author.id)
        if not decision.allowed:
            if self._has_real_gate():
                profile = gate_res.resolved.profile
                ha_user = gate_res.resolved.ha_user_id
                self.router._audit(
                    discord_user_id=message.author.id,
                    profile=profile,
                    where=where,
                    agent_id=gate_res.resolved.agent_id,
                    outcome="rate_limit",
                    context=Context(user_id=ha_user) if ha_user else None,
                )
            if decision.should_notify:
                await self._send_reply(message, RATE_LIMIT_REPLY)
            return
        # Notes text commands are handled here and never reach the agent.
        # Reaching this point means the gate already authorized the author;
        # _notes_reply double-checks before mutating anything.
        command = parse_notes_command(text)
        if command is not None:
            reply = ERROR_REPLY
            try:
                reply = await self._notes_reply(
                    message.author.id, command, roles=roles, is_dm=is_dm
                )
            except Exception:  # noqa: BLE001 - never let the gateway die
                _LOGGER.exception("Notes command failed")
            await self._send_reply(message, reply or EMPTY_REPLY)
            return
        # Deterministic snapshot command: handled here, never by the agent.
        # This is the only path that can attach a file, and it attaches only
        # image bytes the snapshot code fetched for an allowed camera in
        # this turn. Agent replies never attach anything, whatever the
        # reply text says.
        snapshot_query = parse_snapshot_command(text)
        if snapshot_query is not None:
            result = await self._fetch_snapshot_result(
                message, snapshot_query, roles=roles, is_dm=is_dm
            )
            if result is not None:
                await self._send_snapshot_reply(message, result)
            return
        # "show me <name>" is a snapshot only when it exactly names an
        # allowed camera; otherwise the agent answers it as usual.
        show_me_query = parse_show_me_command(text)
        if show_me_query is not None:
            result = await self._fetch_snapshot_result(
                message, show_me_query, exact_only=True, roles=roles, is_dm=is_dm
            )
            if result is None:
                return
            if result.matched:
                await self._send_snapshot_reply(message, result)
                return
        self._fire_message_event(message, text=text, is_dm=is_dm, roles=roles)
        # A newer turn retires clarify buttons still pending for this
        # conversation, so an old question cannot be answered out of order.
        await self._retire_clarify(key)
        reply, placeholder, follow_up = await self._answer(
            message, text, key, where, roles=roles, is_dm=is_dm
        )
        last = await self._deliver_reply(message, reply or EMPTY_REPLY, placeholder)
        if follow_up:
            await self._attach_clarify(
                last,
                conversation_key=key,
                speaker_id=message.author.id,
                parent_id=parent_id,
            )

    def _fire_message_event(
        self,
        message: discord.Message,
        *,
        text: str,
        is_dm: bool,
        roles: Any = None,
    ) -> None:
        """Fire ``discord_assist_message`` for one accepted message.

        Only called after ``should_respond()`` passes, so rejected messages
        (including unmapped users, which fail closed) never produce an
        event. The event carries the sender's HA identity as its context;
        without one, no event is fired at all.
        """
        ha_user_id = self._ha_user_for(message.author.id, roles, is_dm=is_dm)
        if ha_user_id is None:
            return
        # Discord ids are 64-bit snowflakes, beyond what the frontend can
        # hold as a JS number, so they go out as strings (as Discord's own
        # API sends them) and automations match them reliably.
        message_id = getattr(message, "id", None)
        data: dict[str, object] = {
            "channel_id": str(message.channel.id),
            "channel_name": None if is_dm else getattr(message.channel, "name", None),
            "is_dm": is_dm,
            "discord_user_id": str(message.author.id),
            "ha_user_id": ha_user_id,
            "message_id": None if message_id is None else str(message_id),
            "config_entry_id": self.router.config_entry_id,
        }
        # Event data is stored by the recorder; the privacy option omits
        # the message text entirely instead of blanking it.
        if not self.router.event_exclude_text:
            data["text"] = text
        self.hass.bus.async_fire(
            EVENT_MESSAGE, data, context=Context(user_id=ha_user_id)
        )

    async def _notes_reply(
        self,
        author_id: int,
        command: tuple[str, str],
        *,
        roles: Any = None,
        is_dm: bool | None = None,
    ) -> str:
        """Answer a notes text command for one authorized Discord user."""
        # Fail closed, in depth: should_respond already gated the message,
        # but a note must never be stored for someone with no HA identity.
        if self._ha_user_for(author_id, roles, is_dm=is_dm) is None:
            return "You are not authorized to use standing preferences."
        store = getattr(self.router, "notes_store", None)
        if store is None:
            return "Standing preferences are not available right now."
        action, argument = command
        if action == "add":
            try:
                added = await store.async_add_note(author_id, argument)
            except NoteLimitError:
                return (
                    f"You already have {MAX_NOTES_PER_USER} standing "
                    "preferences. Say 'notes' to see them, then "
                    "'forget note <number>' to remove one first."
                )
            except ValueError:
                return "That note was empty after cleaning, so I did not save it."
            return f"Remembered: {added}"
        if action == "list":
            notes = await store.async_notes_for(author_id)
            if not notes:
                return (
                    "You have no standing preferences saved. "
                    "Say 'remember: <note>' to add one."
                )
            lines = ["Your standing preferences:"]
            lines.extend(
                f"{index}. {note}" for index, note in enumerate(notes, start=1)
            )
            return "\n".join(lines)
        # action == "forget"
        try:
            index = int(argument)
        except ValueError:
            return "Usage: forget note <number> (say 'notes' to see the numbers)."
        removed = await store.async_remove_note(author_id, index)
        if removed is None:
            return f"You do not have a note {index}. Say 'notes' to see them."
        return f"Forgot note {index}: {removed}"

    async def send_timer_message(
        self, channel_id: int, text: str, mention_user_id: int | None
    ) -> None:
        """Post a timer announcement in a channel.

        The mention is the single explicit opt-in exception to the client's
        no-mentions default: only the user who set the timer is mentioned,
        and only when the caller passes their id (the timer_mention option).
        """
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.HTTPException:
                _LOGGER.warning(
                    "Could not find channel %s for a timer announcement", channel_id
                )
                return
        if mention_user_id is not None:
            allowed_mentions = discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[discord.Object(id=mention_user_id)],
                replied_user=False,
            )
            text = f"<@{mention_user_id}> {text}"
        else:
            allowed_mentions = discord.AllowedMentions.none()
        await self.send_to_channel(channel, text, allowed_mentions=allowed_mentions)

    async def _send_reply(self, message: discord.Message, reply: str) -> Any:
        """First piece replies to the message (no ping); the rest follow it.

        If the original message was deleted meanwhile, Discord posts the
        reply as a plain message instead of failing. Returns the last
        message sent, or None.
        """
        reference = message.to_reference(fail_if_not_exists=False)
        last = None
        for part in chunk_message(reply):
            try:
                if reference is not None:
                    last = await self.send_to_channel(
                        message.channel,
                        part,
                        reference=reference,
                        mention_author=False,
                    )
                    reference = None
                else:
                    last = await self.send_to_channel(message.channel, part)
            except discord.HTTPException as err:
                self.recent_errors.record(err, source="send_reply")
                _LOGGER.warning(
                    "Failed to send reply to channel %s", message.channel.id
                )
                break
        return last

    async def _post_placeholder(
        self, message: discord.Message
    ) -> discord.Message | None:
        """Post the slow-answer placeholder as a reply, best-effort."""
        reference = message.to_reference(fail_if_not_exists=False)
        try:
            if reference is not None:
                return await self.send_to_channel(
                    message.channel,
                    PLACEHOLDER_REPLY,
                    reference=reference,
                    mention_author=False,
                )
            return await self.send_to_channel(message.channel, PLACEHOLDER_REPLY)
        except discord.HTTPException as err:
            self.recent_errors.record(err, source="placeholder")
            _LOGGER.warning(
                "Failed to send placeholder to channel %s", message.channel.id
            )
            return None

    async def _deliver_reply(
        self,
        message: discord.Message,
        reply: str,
        placeholder: discord.Message | None,
    ) -> Any:
        """Deliver a reply, editing the placeholder in place when one exists.

        The first chunk replaces the placeholder text; any remaining chunks
        are sent as follow-up messages. If the edit fails, fall back to
        sending the whole reply as new messages. Returns the last message
        of the reply, or None.
        """
        if placeholder is None:
            return await self._send_reply(message, reply)
        chunks = chunk_message(reply)
        last = placeholder
        try:
            await placeholder.edit(
                content=chunks[0],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as err:
            self.recent_errors.record(err, source="placeholder")
            _LOGGER.warning(
                "Failed to edit placeholder in channel %s", message.channel.id
            )
            return await self._send_reply(message, reply)
        for part in chunks[1:]:
            try:
                last = await self.send_to_channel(message.channel, part)
            except discord.HTTPException as err:
                self.recent_errors.record(err, source="send_reply")
                _LOGGER.warning(
                    "Failed to send reply to channel %s", message.channel.id
                )
                break
        return last

    async def _process_detailed(self, **kwargs: Any) -> DetailedReply:
        """Run a turn keeping continue_conversation, via the router if it can.

        Router doubles that only expose ``process()`` fall back to
        speech-only with no follow-up signal.
        """
        detailed = getattr(self.router, "process_detailed", None)
        if detailed is not None and inspect.iscoroutinefunction(detailed):
            return await detailed(**kwargs)
        return DetailedReply(speech=await self.router.process(**kwargs))

    async def _attach_clarify(
        self,
        message: Any,
        *,
        conversation_key: str,
        speaker_id: int,
        parent_id: int | None,
    ) -> None:
        """Put Yes / No buttons on a reply that asks the speaker something."""
        store = self.button_store
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        if store is None or message is None or not hasattr(message, "edit"):
            return
        group_id = secrets.token_urlsafe(6)
        records = [
            await store.record(
                ANSWER_ACTION,
                payload={
                    "conversation_key": conversation_key,
                    "answer": answer,
                    "channel_id": channel_id,
                    "parent_id": parent_id,
                },
                # Only the person who was asked can answer.
                allowed_user_ids=(speaker_id,),
                group_id=group_id,
            )
            for answer in CLARIFY_ANSWERS
        ]
        view = discord.ui.View(timeout=None)
        for record in records:
            view.add_item(
                discord.ui.Button(
                    label=record.payload["answer"],
                    style=(
                        discord.ButtonStyle.success
                        if record.payload["answer"] == "Yes"
                        else discord.ButtonStyle.secondary
                    ),
                    custom_id=record.custom_id,
                )
            )
        # Dispatch goes through on_interaction; a live view would sit in
        # discord.py's view store forever.
        view.stop()
        try:
            await message.edit(view=view)
        except discord.HTTPException:
            _LOGGER.warning("Failed to add clarify buttons", exc_info=True)
            await store.async_remove_where(lambda r: r.group_id == group_id)
            return
        message_id = getattr(message, "id", None)
        if isinstance(message_id, int) and isinstance(channel_id, int):
            await store.bind_message(
                [r.record_id for r in records],
                channel_id=channel_id,
                message_id=message_id,
            )

    async def _retire_clarify(self, conversation_key: str) -> None:
        """Drop pending clarify buttons of a conversation, stripping them."""
        if self.button_store is None:
            return
        removed = await self.button_store.async_remove_where(
            lambda r: (
                r.action == ANSWER_ACTION
                and r.payload.get("conversation_key") == conversation_key
            )
        )
        seen: set[tuple[int, int]] = set()
        for record in removed:
            if record.channel_id is None or record.message_id is None:
                continue
            target = (record.channel_id, record.message_id)
            if target in seen:
                continue
            seen.add(target)
            try:
                channel = self.get_channel(record.channel_id)
                if channel is None:
                    continue
                old = await channel.fetch_message(record.message_id)
                await old.edit(view=None)
            except Exception:  # noqa: BLE001 - the records are already gone
                _LOGGER.debug("Could not strip old clarify buttons", exc_info=True)

    async def _answer_pressed(
        self, record: ButtonRecord, interaction: Any
    ) -> ButtonOutcome:
        """A Yes / No press: the answer is the speaker's next turn."""
        payload = record.payload
        key = payload["conversation_key"]
        channel = getattr(interaction, "channel", None)
        channel_id = payload.get("channel_id") or getattr(
            interaction, "channel_id", None
        )
        user = interaction.user
        is_dm = isinstance(channel, discord.DMChannel)
        where = MessageContext(
            display_name=getattr(user, "display_name", None),
            channel_name=None if is_dm else getattr(channel, "name", None),
            channel_id=channel_id,
            # Threads keep their parent's room and area context.
            parent_id=payload.get("parent_id"),
        )
        follow_up = False
        roles = await self._resolve_roles(user, getattr(interaction, "guild", None))
        process_kwargs: dict[str, Any] = {
            "text": payload["answer"],
            "discord_user_id": user.id,
            "conversation_key": key,
            "where": where,
        }
        if roles is not None:
            process_kwargs["role_ids"] = roles
        if self._has_real_gate():
            process_kwargs["is_dm"] = is_dm
        try:
            detailed = await self._process_detailed(**process_kwargs)
            reply = detailed.speech or EMPTY_REPLY
            follow_up = needs_clarify_buttons(
                detailed.speech,
                detailed.continue_conversation,
                heuristic=bool(
                    getattr(self.router, "clarify_buttons_heuristic", False)
                ),
            )
        except RateLimited:
            reply = RATE_LIMIT_REPLY
        except AgentTimeout:
            reply = TIMEOUT_REPLY
        except Exception:  # noqa: BLE001 - never let the gateway die
            _LOGGER.exception("Clarify button processing failed")
            reply = ERROR_REPLY
        last = None
        if channel is not None:
            for part in chunk_message(f"{payload['answer']}: {reply}"):
                try:
                    last = await self.send_to_channel(channel, part)
                except discord.HTTPException:
                    _LOGGER.warning("Failed to send clarify reply")
                    break
        if follow_up:
            await self._attach_clarify(
                last,
                conversation_key=key,
                speaker_id=user.id,
                parent_id=payload.get("parent_id"),
            )
        # Strip the old buttons but keep the question as it was.
        return ButtonOutcome(retire=True)

    async def _fetch_snapshot_result(
        self,
        message: discord.Message,
        query: str,
        *,
        exact_only: bool = False,
        roles: Any = None,
        is_dm: bool | None = None,
    ) -> SnapshotResult | None:
        """Run the snapshot fetch with the capped typing indicator.

        Returns None when the user has no HA identity: fail closed and
        stay silent, exactly like an unauthorized agent request.
        """
        typing_task = asyncio.create_task(_bounded_typing(message.channel))
        kwargs: dict[str, Any] = {
            "query": query,
            "discord_user_id": message.author.id,
            "exact_only": exact_only,
        }
        if roles is not None:
            kwargs["role_ids"] = roles
        if is_dm is not None and self._has_real_gate():
            kwargs["is_dm"] = is_dm
        try:
            return await self.router.process_snapshot(**kwargs)
        except PermissionError:
            # should_respond already gated this, but fail closed if the
            # mapping changed between the check and here: stay silent.
            return None
        except Exception as err:  # noqa: BLE001 - never let the gateway die
            self.recent_errors.record(err, source="snapshot")
            _LOGGER.exception("Snapshot processing failed")
            return SnapshotResult(text=ERROR_REPLY, matched=True)
        finally:
            typing_task.cancel()
            await asyncio.gather(typing_task, return_exceptions=True)

    async def _send_snapshot_reply(
        self, message: discord.Message, result: SnapshotResult
    ) -> None:
        """Send a snapshot result; attach only bytes fetched this turn."""
        kwargs: dict[str, Any] = {}
        reference = message.to_reference(fail_if_not_exists=False)
        if reference is not None:
            kwargs.update(reference=reference, mention_author=False)
        if result.image_content is not None:
            kwargs["file"] = discord.File(
                io.BytesIO(result.image_content), filename=result.filename
            )
        try:
            await self.send_to_channel(message.channel, result.text, **kwargs)
        except discord.HTTPException as err:
            self.recent_errors.record(err, source="snapshot")
            _LOGGER.warning(
                "Failed to send snapshot reply to channel %s", message.channel.id
            )

    async def _answer(
        self,
        message: discord.Message,
        text: str,
        key: str,
        where: MessageContext,
        *,
        roles: Any = None,
        is_dm: bool | None = None,
    ) -> tuple[str, discord.Message | None, bool]:
        """Process the message with a capped typing indicator and a placeholder.

        Typing runs in a background task bounded by TYPING_CAP_SECONDS and
        is cancelled as soon as the answer is ready; it can never raise
        into the answer path or re-run the agent. The agent runs as its own
        task: if it has not answered after ``placeholder_delay`` seconds, a
        placeholder reply is posted and returned alongside the final text
        so the caller can edit it in place. Fast answers never see one.
        Timeout and error outcomes are mapped to their reply text here so
        those paths can edit the placeholder too.
        """
        typing_task = asyncio.create_task(_bounded_typing(message.channel))
        process_kwargs: dict[str, Any] = {
            "text": text,
            "discord_user_id": message.author.id,
            "conversation_key": key,
            "where": where,
            "rate_checked": True,
        }
        if roles is not None:
            process_kwargs["role_ids"] = roles
        if is_dm is not None and self._has_real_gate():
            process_kwargs["is_dm"] = is_dm
        task = asyncio.create_task(self._process_detailed(**process_kwargs))
        placeholder: discord.Message | None = None
        try:
            done, _ = await asyncio.wait({task}, timeout=self.placeholder_delay)
            if not done:
                placeholder = await self._post_placeholder(message)
            detailed = await task
        except AgentTimeout as err:
            self.recent_errors.record(err, source="on_message")
            return TIMEOUT_REPLY, placeholder, False
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as err:  # noqa: BLE001 - never let the gateway die
            self.recent_errors.record(err, source="on_message")
            _LOGGER.exception("Conversation processing failed")
            return ERROR_REPLY, placeholder, False
        finally:
            typing_task.cancel()
            await asyncio.gather(typing_task, return_exceptions=True)
        follow_up = needs_clarify_buttons(
            detailed.speech,
            detailed.continue_conversation,
            heuristic=bool(getattr(self.router, "clarify_buttons_heuristic", False)),
        )
        return detailed.speech, placeholder, follow_up
