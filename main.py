import logging
import os
import re
from datetime import datetime
from typing import Literal, Optional, Union

import discord
import pytz
from discord import app_commands

from db_utils import (
    init_db, set_config, get_config,
    cancel_bracket, get_active_bracket, get_bracket_history,
    add_bot_admin, remove_bot_admin, get_bot_admins, is_bot_admin, reset_guild,
    add_season, get_seasons, remove_season,
    add_custom_feature, get_custom_features,
    remove_custom_feature, set_custom_feature_enabled, count_custom_features,
    get_custom_feature_by_command, set_custom_feature_access, update_custom_feature,
    get_rename_post_by_message_id, record_forward_nomination, rename_key,
    set_custom_feature_schedule,
    mark_guild_removed, clear_guild_removed,
)
from bot_features import (
    process_rename,
    process_custom_daily,
    scheduler_loop,
    build_mystats,
    build_contributors,
    build_config,
    pack_lines,
    rename_cooldown_remaining,
    DATA_GRACE_DAYS,
)
from bracket import (
    start_bracket,
    start_season_bracket,
    start_test_bracket,
    get_bracket_status_text,
    force_bracket_advance,
    restore_pre_bracket_server,
)
import bestof
import credits
import nsfw

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("discord.http").setLevel(logging.WARNING)
logging.getLogger("discord.client").setLevel(logging.ERROR)

log = logging.getLogger(__name__)

__version__ = "1.0.0"
_ISSUES_URL = "https://github.com/LoopRook/Multivitamin/issues"

TOKEN = os.getenv("DISCORD_TOKEN")

# ── Shared config tables ──────────────────────────────────────────────────────

_FEATURE_MAP: dict[str, tuple[str, str]] = {
    "quote":      ("enable_daily_quote", "Daily Quote"),
    "cooldown":   ("enable_cooldown",    "Cooldown"),
    "openrename": ("rename_open",        "Open /rename (anyone may trigger a rename)"),
    "blocklist":  ("blocklist_enabled",  "Slur blocklist"),
}

# Cap on admin-defined "X of the day" features per guild (bounds scheduler cost).
_MAX_CUSTOM_FEATURES = 10

# Channels/threads a picker may offer for reading from or posting into. Threads
# count (a forum post IS a thread), so a forum thread is selectable everywhere.
# The forum/media *containers* are left out on purpose: they hold threads, not
# messages, so there's nothing to sample from or post directly into one.
_PICKABLE_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
]

# Content types offered by /feature setup.
_CUSTOM_TYPE_HELP = {
    "media": "any image/gif/video upload or media link",
    "link":  "any web link",
    "music": "YouTube / Spotify / SoundCloud links",
    "text":  "a line of text",
}


def _valid_hhmm(t: str) -> bool:
    """True if *t* is a valid 24-hour H:MM / HH:MM time."""
    try:
        h, m = t.split(":")
        return 0 <= int(h) <= 23 and 0 <= int(m) <= 59
    except Exception:
        return False

# Curated timezones for the /setup dropdown; anything else via `/config timezone`.
_COMMON_TIMEZONES = [
    "US/Eastern", "US/Central", "US/Mountain", "US/Pacific", "America/Sao_Paulo",
    "Europe/London", "Europe/Paris", "Europe/Berlin", "Europe/Moscow", "Asia/Kolkata",
    "Asia/Shanghai", "Asia/Tokyo", "Australia/Sydney", "Pacific/Auckland", "UTC",
]

_WELCOME_TEXT = (
    "👋 **Thanks for the invite. I'm Moniker.**\n"
    "Every day I rename your server after a community-submitted quote, run reaction-seeded "
    "bracket championships, and can post any 'X of the day' you like: meme, critter, song, and more.\n\n"
    "**Get started:** run **`/setup`** and I'll walk you through your channels, timezone, and "
    "rename schedule. Then `/help` shows every command.\n"
    "*(Slash commands can take a few minutes to appear right after inviting.)*\n\n"
    "*Yours, Mr. Moniker* 🎩"
)

# Old prefix commands people might still type — nudge them to slash.
_LEGACY_HINTS = {
    "!help", "!commands", "!setup", "!rename", "!song",
    "!mystats", "!bracketstatus", "!showconfig", "!startbracket", "!testbracket",
}


def build_help_embed(is_admin: bool = False, is_manager: bool = False) -> discord.Embed:
    """
    Slash-command reference grouped by category.
    Admin-only sections are included only when *is_admin* is True; the bot-admin
    roster section is shown only to *is_manager* (Manage Server) users.
    """
    embed = discord.Embed(
        title="📖 Command Reference",
        description="All commands are slash (`/`) commands. Type `/` and pick Moniker from the list.\n"
                    f"🐛 Found a bug or have an idea? [Open an issue]({_ISSUES_URL}).",
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=f"Moniker v{__version__}")
    embed.add_field(
        name="🌐 Everyone",
        value=(
            "`/rename`: trigger a rename now\n"
            "`/mystats`: your submission counts and last picks\n"
            "`/bracket history`: past bracket champions (hall of champions)\n"
            "`/help`: show this list\n"
            "*Plus any per-feature commands this server has made (e.g. `/meme`, `/song`).*"
        ),
        inline=False,
    )
    if not is_admin:
        return embed

    embed.add_field(
        name="📺 Channels (Admin)",
        value=(
            "`/setup`: pick or create every channel (quote, icon, post, best-of). "
            "Its dropdowns apply as picked, so re-run it any time to change one channel.\n"
            "*(The bracket channel is picked per-run in `/bracket start`.)*"
        ),
        inline=False,
    )
    embed.add_field(
        name="🎚️ Features & Scheduling (Admin)",
        value=(
            "`/config feature <quote|cooldown|openrename|blocklist> <on/off>`\n"
            "*(openrename: anyone may use `/rename`. blocklist: skip quotes with slurs/hate "
            "terms (on by default). Bracket tracking is always on once a Post Channel is set.)*\n"
            "`/config blocklist <add|remove|list> [word]`: your server's extra blocked words\n"
            "`/config timezone <tz>`: IANA name, e.g. `US/Eastern`\n"
            "`/config schedule`: **guided** rename time and frequency (daily, every N days, or weekdays)\n"
            "`/config credits`: **guided** contributor naming (nickname or username, and @tagging)\n"
            "`/config bestof [repeat]`: emoji for repeat best-of nominations (default 🔁, up to 3)\n"
            "`/config nsfw [restrict]`: keep posts from age-restricted (NSFW) channels in age-restricted channels "
            "(on by default; turning it off needs Manage Server)"
        ),
        inline=False,
    )
    embed.add_field(
        name="🗓️ Features (Admin): your own recurring posts",
        value=(
            "`/feature setup`: **guided** setup (channels, type, then name, command, time, emoji)\n"
            "Each feature gets its **own command** (a feature named `meme` becomes `/meme`, run on demand here).\n"
            "types: `media` (memes/gifs/images), `link`, `music`, `text`\n"
            "`/feature list` · `/feature toggle <command> <on/off>` · `/feature remove <command>`\n"
            "`/feature edit <command> [name] [type] [source] [destination] [time] [emoji]`\n"
            "`/feature schedule <command>`: **guided** cadence (every N days or weekdays) and time\n"
            "`/feature access <command> <admin|everyone|role> [role]`: who can run it\n"
            "`/preview <command>`: dry-run it (like `/preview rename`)"
        ),
        inline=False,
    )
    embed.add_field(
        name="🏆 Bracket (Admin)",
        value=(
            "`/bracket start`: **guided** launcher for where it posts, scope, size, voting, pacing, and source\n"
            "`/bracket test`: test bracket with random scores\n"
            "`/bracket forceadvance` · `/bracket status` · `/bracket cancel`"
        ),
        inline=False,
    )
    embed.add_field(
        name="📅 Seasons (Admin)",
        value=(
            "`/season`: **guided** panel to add (form), list, and remove named date windows\n"
            "Pick a season as the scope in `/bracket start`."
        ),
        inline=False,
    )
    embed.add_field(
        name="ℹ️ Info & Preview (Admin)",
        value=(
            "`/showconfig`: current settings and health warnings\n"
            "`/contributors <quote|icon>`: submission leaderboard\n"
            "`/preview <rename|command>`: dry-run a rename or a feature, here only\n"
            "`/setup`: quick setup guide"
        ),
        inline=False,
    )
    if is_manager:
        embed.add_field(
            name="👑 Bot Admins (Manage Server only)",
            value=(
                "`/admin add <user>`: grant bot-admin access\n"
                "`/admin remove <user>`: revoke bot-admin access\n"
                "`/admin list`: list current bot-admins\n"
                "`/admin reset`: 🛑 **permanently** wipe ALL this server's data (no undo)"
            ),
            inline=False,
        )
    return embed


def _parse_season_dates(start_str: str, end_str: str, tz) -> tuple[str, str]:
    """
    Parse two YYYY-MM-DD dates (interpreted in *tz*) into ISO UTC bounds:
    the start's 00:00:00 and the end's 23:59:59. Raises ValueError on a bad
    format or if the end date precedes the start date.
    """
    start_d = datetime.strptime(start_str, "%Y-%m-%d")
    end_d   = datetime.strptime(end_str,   "%Y-%m-%d")
    start_utc = tz.localize(start_d.replace(hour=0,  minute=0,  second=0)).astimezone(pytz.utc)
    end_utc   = tz.localize(end_d.replace(hour=23, minute=59, second=59)).astimezone(pytz.utc)
    if end_utc < start_utc:
        raise ValueError("end date precedes start date")
    return start_utc.isoformat(), end_utc.isoformat()


# ── Client ────────────────────────────────────────────────────────────────────

class QotdClient(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        # message_content is required to scan quote/icon/song channel history.
        intents.message_content = True
        # members populates the member cache, without which guild.get_member()
        # returns None for anyone not incidentally cached — and every contributor
        # credit would silently fall back to its stale stored name.
        intents.members = True
        # Quotes are member-written text the bot re-posts verbatim (seed lists,
        # tallies, announcements). Default to pinging nobody so a quote containing
        # @everyone or <@id> can't make the bot ping on someone's behalf; the one
        # place that intentionally pings (champion credit) opts in per-send.
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self._scheduler_task = None
        self._feature_cmds_loaded = False
        self._guilds_needing_sync: list[int] = []

    async def setup_hook(self) -> None:
        # Runs once after login, before the gateway connects — good place to
        # prepare the DB and register/sync slash commands globally.
        self._guilds_needing_sync = init_db() or []
        await self.tree.sync()
        log.info("✅ Slash commands synced globally.")

    async def on_ready(self) -> None:
        log.info("✅ Logged in as %s (%d guild(s))", self.user, len(self.guilds))
        # (Re)start the scheduler, cancelling any stale task from a prior connect.
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            log.info("🔄 Cancelled stale scheduler task.")
        self._scheduler_task = self.loop.create_task(scheduler_loop(self), name="scheduler_loop")
        log.info("⏰ Scheduler started.")

        # Re-wire each guild's per-feature commands (e.g. /meme) into the tree so
        # their callbacks work after a restart. Discord already has them registered
        # from when they were created, so this is in-memory only (no sync). Guilds
        # whose commands changed during a DB migration this boot are re-synced once.
        # Guarded so reconnects don't repeat it.
        if not self._feature_cmds_loaded:
            for g in self.guilds:
                try:
                    _register_guild_feature_commands(g.id)
                except Exception:
                    log.exception("[%s] Failed to load feature commands.", g.id)
            for gid in self._guilds_needing_sync:
                try:
                    await self.tree.sync(guild=discord.Object(id=gid))
                except discord.HTTPException as e:
                    log.warning("[%s] Migration command sync failed: %s", gid, e)
            self._feature_cmds_loaded = True
            log.info("🔀 Per-guild feature commands loaded (%d re-synced).", len(self._guilds_needing_sync))

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("➕ Joined guild %s (%s)", guild.id, guild.name)
        get_config(guild.id)  # ensure a config row exists
        clear_guild_removed(guild.id)  # re-added within the grace window: cancel any pending deletion

        # Prefer to DM whoever added the bot (private — no channel noise). Fall
        # back to a channel only if the DM can't be delivered or we can't tell
        # who invited it (needs View Audit Log for the lookup).
        inviter = await self._find_inviter(guild)
        if inviter and await self._try_dm(
            inviter, f"👋 You added me to **{guild.name}**!\n\n{_WELCOME_TEXT}"
        ):
            log.info("[%s] Sent welcome DM to inviter %s.", guild.id, inviter.id)
            return

        channel = _welcome_channel(guild)
        if channel:
            try:
                await channel.send(_WELCOME_TEXT)
            except discord.HTTPException as e:
                log.warning("[%s] Could not send welcome message: %s", guild.id, e)

    async def _find_inviter(self, guild: discord.Guild):
        """Who added the bot, via the audit log. None if unavailable (missing View Audit Log, etc.)."""
        me = self.user
        if me is None:
            return None
        try:
            async for entry in guild.audit_logs(limit=8, action=discord.AuditLogAction.bot_add):
                if entry.target and entry.target.id == me.id:
                    return entry.user
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    async def _try_dm(self, user, text: str) -> bool:
        """DM a user; return True on success, False if it couldn't be delivered."""
        if user is None or getattr(user, "bot", False):
            return False
        try:
            await user.send(text)
            return True
        except discord.HTTPException:
            return False

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # Schedule the guild's data for deletion after a grace period. A re-invite
        # within the window cancels it (on_guild_join clears the stamp); otherwise
        # the daily purge job deletes it. See PRIVACY.md.
        mark_guild_removed(guild.id)
        log.info("➖ Removed from guild %s (%s) — data scheduled for deletion in %d days.",
                 guild.id, guild.name, DATA_GRACE_DAYS)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        # Best-of nominations: react to forwards of rename cards in the source channel.
        await self._handle_forward_nomination(message)

        # The bot uses slash commands now; nudge anyone still typing old ! commands.
        first = message.content.strip().lower().split(" ", 1)[0]
        if first in _LEGACY_HINTS:
            try:
                await message.channel.send(
                    "ℹ️ I've moved to **slash commands**. Type `/help` to see everything "
                    "(start typing `/` and pick me from the list)."
                )
            except discord.HTTPException:
                pass

    async def _handle_forward_nomination(self, message: discord.Message) -> None:
        """
        In the configured best-of source channel, react to native forwards of
        rename cards: ℹ️ when it's a valid, first-time nomination (counted), 🔁 when
        that rename was already forwarded here. Non-forwards, and forwards of
        anything that isn't a tracked rename, are ignored.
        """
        cfg = get_config(message.guild.id)
        source_id = cfg["bracket_source_channel"]
        if not source_id or message.channel.id != source_id:
            return
        ref = message.reference
        if not ref or getattr(ref, "type", None) != discord.MessageReferenceType.forward or not ref.message_id:
            return
        post = get_rename_post_by_message_id(message.guild.id, ref.message_id)
        if not post:
            return  # forwarded something that isn't a tracked rename
        # Dedup on the rename (any copy of the same card), not the quote text, so a
        # later card that reuses a quote is still a fresh nomination.
        is_new = record_forward_nomination(message.guild.id, message.channel.id,
                                           rename_key(post), message.id)
        added = 0
        for emoji in ([bestof.COUNTED] if is_new else bestof.repeat_reactions(cfg)):
            try:
                await message.add_reaction(emoji)
                added += 1
            except discord.HTTPException as e:
                log.warning("[%s] Could not react %s on a best-of forward: %s", message.guild.id, emoji, e)
        if not added and not is_new:
            # None of the configured emoji worked (e.g. a custom one was deleted):
            # still mark the repeat so members aren't left guessing.
            try:
                await message.add_reaction(bestof.DEFAULT_REPEAT[0])
            except discord.HTTPException:
                pass


client = QotdClient()


def _welcome_channel(guild: discord.Guild) -> Optional[discord.abc.Messageable]:
    """Best channel to greet a new guild in: system channel, else first sendable text channel."""
    me = guild.me
    if guild.system_channel and guild.system_channel.permissions_for(me).send_messages:
        return guild.system_channel
    for ch in guild.text_channels:
        if ch.permissions_for(me).send_messages:
            return ch
    return None


# ── Permission checks ─────────────────────────────────────────────────────────

def _perms(interaction: discord.Interaction) -> tuple[bool, bool]:
    """Return (is_admin, is_manager). is_admin = Manage Server OR bot-admin."""
    is_manager = interaction.user.guild_permissions.manage_guild
    is_admin   = is_manager or is_bot_admin(interaction.guild_id, interaction.user.id)
    return is_admin, is_manager


# ── Per-guild feature commands (e.g. /meme) ───────────────────────────────────
# Feature commands are registered per guild (guild-scoped), so they exist only in
# the server that defined them and update instantly. Names can't collide with the
# bot's global commands/groups.

_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_RESERVED_COMMAND_NAMES = {
    "help", "setup", "showconfig", "contributors", "preview", "mystats", "rename",
    "feature", "bracket", "season", "admin", "config",
    "daily",  # legacy group name — keep reserved so old muscle memory can't be shadowed
}


def _normalize_command_slug(raw: str) -> Optional[str]:
    """Lowercase/trim a command slug and validate it. Returns None if invalid or reserved."""
    s = (raw or "").strip().lower().lstrip("/")
    if not _SLUG_RE.match(s) or s in _RESERVED_COMMAND_NAMES:
        return None
    return s


def _can_run_feature(interaction: discord.Interaction, feat) -> bool:
    """Whether *interaction.user* may run this feature's command."""
    is_admin, _ = _perms(interaction)
    if is_admin:
        return True
    access = feat["run_access"] or "admin"
    if access == "everyone":
        return True
    if access == "roles":
        role_ids = {int(r) for r in (feat["run_roles"] or "").split(",") if r.strip().isdigit()}
        return any(role.id in role_ids for role in getattr(interaction.user, "roles", []))
    return False


def _make_feature_command(command: str, display_name: str) -> app_commands.Command:
    """Build a guild-scoped slash command that posts the named feature on demand."""
    async def _callback(interaction: discord.Interaction):
        feat = get_custom_feature_by_command(interaction.guild_id, command)
        if not feat:
            await interaction.response.send_message(
                "⚠️ That command is no longer configured.", ephemeral=True)
            return
        if not feat["enabled"]:
            await interaction.response.send_message(
                f"⚠️ **{feat['name']}** is currently paused.", ephemeral=True)
            return
        if not _can_run_feature(interaction, feat):
            await interaction.response.send_message(
                "⚠️ You don't have permission to use this command here.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, detail = await process_custom_daily(
            interaction.guild_id, client, feat,
            override_post_channel=interaction.channel, on_demand=True)
        await interaction.followup.send("✅ Posted." if ok else f"⚠️ {detail}", ephemeral=True)

    desc = f"Post a random '{display_name}' now"[:100]
    return app_commands.Command(name=command, description=desc, callback=_callback)


def _register_guild_feature_commands(guild_id: int) -> None:
    """Rebuild a guild's feature commands in the in-memory tree (no network sync)."""
    gobj = discord.Object(id=guild_id)
    for existing in list(client.tree.get_commands(guild=gobj)):
        client.tree.remove_command(existing.name, guild=gobj)
    for feat in get_custom_features(guild_id):
        if feat["command"]:
            client.tree.add_command(_make_feature_command(feat["command"], feat["name"]), guild=gobj)


async def sync_guild_feature_commands(guild_id: int) -> None:
    """Rebuild + push a guild's feature commands to Discord. Call after any change."""
    _register_guild_feature_commands(guild_id)
    try:
        await client.tree.sync(guild=discord.Object(id=guild_id))
    except discord.HTTPException as e:
        log.warning("[%s] Failed to sync guild feature commands: %s", guild_id, e)


def admin_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        is_admin, _ = _perms(interaction)
        return is_admin
    return app_commands.check(predicate)


def manager_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        return interaction.user.guild_permissions.manage_guild
    return app_commands.check(predicate)


@client.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        text = "⚠️ You don't have permission to use this command."
    else:
        log.exception("Slash command error in guild %s: %s", interaction.guild_id, error)
        text = "⚠️ Something went wrong running that command."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


# ── /config group ─────────────────────────────────────────────────────────────

config_group = app_commands.Group(name="config", description="Server configuration", guild_only=True)


# Channels are set in the /setup wizard (its selects apply as picked, so it
# doubles as the single-channel changer) — no per-channel setter commands.
@config_group.command(name="feature", description="Enable or disable a feature")
@app_commands.describe(feature="Which feature", enabled="Turn it on or off")
@admin_only()
async def config_feature(interaction: discord.Interaction,
                         feature: Literal["quote", "cooldown", "openrename", "blocklist"], enabled: bool):
    field, label = _FEATURE_MAP[feature]
    set_config(interaction.guild_id, field, 1 if enabled else 0)
    if feature == "openrename":
        msg = ("✅ `/rename` is open to **everyone**." if enabled
               else "✅ `/rename` is now **admins only**.")
    elif feature == "blocklist":
        msg = ("✅ Slur blocklist **on**. Quotes with slurs or hate terms are skipped."
               if enabled else
               "✅ Slur blocklist **off**. No quotes are filtered.")
    else:
        msg = f"✅ {label} feature {'enabled' if enabled else 'disabled'}."
    await interaction.response.send_message(msg, ephemeral=True)


@config_group.command(name="blocklist", description="Manage this server's extra blocked words (slurs are blocked by default)")
@app_commands.describe(action="add, remove, or list", word="the word to add or remove")
@admin_only()
async def config_blocklist(interaction: discord.Interaction,
                           action: Literal["add", "remove", "list"], word: Optional[str] = None):
    import moderation
    cfg = get_config(interaction.guild_id)
    custom = moderation.parse_custom(cfg["blocklist_custom"])
    if action == "list":
        extra = ", ".join(sorted(custom)) if custom else "*(none)*"
        note = "" if cfg["blocklist_enabled"] else "\n⚠️ The blocklist is currently **off** (`/config feature blocklist true`)."
        await interaction.response.send_message(
            f"🛡️ **Blocklist**: a built-in slur/hate list is always active. "
            f"Your server's extra words: {extra}{note}", ephemeral=True)
        return
    w = (word or "").strip().lower()
    if not w:
        await interaction.response.send_message("⚠️ Give a word to add or remove.", ephemeral=True)
        return
    if action == "add":
        custom.add(w)
        msg = f"✅ Added `{w}` to this server's blocklist."
    else:
        custom.discard(w)
        msg = f"✅ Removed `{w}` from this server's blocklist (built-in terms can't be removed)."
    set_config(interaction.guild_id, "blocklist_custom", ",".join(sorted(custom)))
    await interaction.response.send_message(msg, ephemeral=True)


@config_group.command(name="timezone", description="Set the server timezone (IANA name)")
@app_commands.describe(tz="e.g. US/Eastern, Europe/London, Asia/Tokyo")
@admin_only()
async def config_timezone(interaction: discord.Interaction, tz: str):
    try:
        pytz.timezone(tz)
    except pytz.exceptions.UnknownTimeZoneError:
        await interaction.response.send_message(
            f"⚠️ Unknown timezone `{tz}`. Use a tz database name, e.g. `US/Eastern`, `Europe/London`.\n"
            f"Full list: <https://en.wikipedia.org/wiki/List_of_tz_database_time_zones>",
            ephemeral=True,
        )
        return
    set_config(interaction.guild_id, "timezone", tz)
    await interaction.response.send_message(f"✅ Timezone set to `{tz}`.", ephemeral=True)


@config_group.command(name="bestof", description="Choose the reaction for repeat best-of nominations")
@app_commands.describe(repeat="Up to 3 emoji, e.g. 🔁 ⏰. 'default' resets; leave empty to see the current one")
@admin_only()
async def config_bestof(interaction: discord.Interaction, repeat: Optional[str] = None):
    gid = interaction.guild_id
    if repeat is None:
        current = " ".join(bestof.repeat_reactions(get_config(gid)))
        await interaction.response.send_message(
            f"When a card was already nominated in the best-of channel, I react with {current}.\n"
            "Change it with `/config bestof repeat:` and up to 3 emoji, or `default` for 🔁.",
            ephemeral=True)
        return
    if repeat.strip().lower() == "default":
        chosen = list(bestof.DEFAULT_REPEAT)
        set_config(gid, "repeat_reactions", None)
    else:
        chosen, err = bestof.parse_repeat(repeat, lambda eid: client.get_emoji(eid) is not None)
        if err:
            await interaction.response.send_message(f"⚠️ {err}", ephemeral=True)
            return
        set_config(gid, "repeat_reactions", " ".join(chosen))
    await interaction.response.defer(ephemeral=True)
    await _refresh_source_instructions(interaction.guild)
    await interaction.followup.send(
        f"✅ Repeat nominations will get {' '.join(chosen)}. "
        "Cards already reacted to keep their old emoji, and nothing loses track of what was nominated.",
        ephemeral=True)


@config_group.command(name="nsfw", description="Keep posts from age-restricted (NSFW) channels in age-restricted channels")
@app_commands.describe(restrict="On (default): content from age-restricted channels only posts to age-restricted ones")
@admin_only()
async def config_nsfw(interaction: discord.Interaction, restrict: Optional[bool] = None):
    gid = interaction.guild_id
    if restrict is None:
        state = ("**on**: content from age-restricted channels only posts to age-restricted "
                 "channels, and renames don't use them" if nsfw.guard_on(get_config(gid))
                 else "**off**: content from age-restricted channels can post to any channel")
        await interaction.response.send_message(
            f"🔞 Age-restricted (NSFW) guard: {state}.\nChange it with `/config nsfw restrict:`.", ephemeral=True)
        return
    # Turning it off makes the server responsible for what gets reposted, so it
    # takes someone who runs the server, not just a bot-admin.
    if not restrict and not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "⚠️ Only members with **Manage Server** can turn this off.", ephemeral=True)
        return
    set_config(gid, "nsfw_guard", 1 if restrict else 0)
    if restrict:
        msg = ("✅ Content from age-restricted channels now only posts to age-restricted channels, "
               "and renames won't use them.")
    else:
        msg = ("✅ Content from age-restricted channels can now post to any channel. That includes "
               "renames: the server name and icon are visible to everyone, including on invites.")
    await interaction.response.send_message(msg, ephemeral=True)


# ── /config schedule — guided rename time + frequency ─────────────────────────
# (The old /config scheduletime quick-setter was folded into this panel's
#  Set-time modal — one way to set the time, not two.)

_INTERVAL_CHOICES = [(1, "Daily"), (2, "Every 2 days"), (3, "Every 3 days"),
                     (5, "Every 5 days"), (7, "Every 7 days"),
                     (14, "Every 14 days"), (30, "Every 30 days")]
_WEEKDAY_CHOICES = [("0", "Monday"), ("1", "Tuesday"), ("2", "Wednesday"), ("3", "Thursday"),
                    ("4", "Friday"), ("5", "Saturday"), ("6", "Sunday")]
_WEEKDAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class _ScheduleTimeModal(discord.ui.Modal, title="Set the rename time"):
    time_in = discord.ui.TextInput(label="Time (24-hour H:MM, server timezone)",
                                   placeholder="8:00", max_length=5)

    def __init__(self, view: "_ScheduleView"):
        super().__init__()
        self._view = view

    async def on_submit(self, interaction: discord.Interaction):
        if not _valid_hhmm(self.time_in.value):
            await interaction.response.send_message(
                "⚠️ Time must be `H:MM` (24-hour), e.g. `8:00`.", ephemeral=True)
            return
        # Draft only — applied when the user presses Save on the panel.
        self._view.pending_time = self.time_in.value.strip()
        await interaction.response.edit_message(content=self._view._render(), view=self._view)


class _ScheduleView(discord.ui.View):
    """
    Guided schedule: cadence (every N days OR specific weekdays) + time. Targets
    the server rename by default, or a custom feature when *feature* is given.
    """
    def __init__(self, author_id: int, guild_id: int, feature=None):
        super().__init__(timeout=300)
        self.author_id   = author_id
        self.guild_id    = guild_id
        self.feature_id  = feature["id"] if feature else None
        self.target_name = feature["name"] if feature else "the server rename"
        if feature:
            wd = (feature["weekdays"] or "").strip()
            self.interval = feature["interval_days"] or 1
            self.pending_time = feature["post_time"]
        else:
            cfg = get_config(guild_id)
            wd = (cfg["quote_weekdays"] or "").strip()
            self.interval = cfg["quote_interval_days"] or 1
            self.pending_time = cfg["quote_time"] or "4:00"
        self.mode     = "weekly" if wd else "interval"
        self.weekdays = {int(x) for x in wd.split(",") if x.strip().isdigit()} if wd else set()
        self._refresh_options()

    def _refresh_options(self) -> None:
        """Rebuild each dropdown's options so the current draft selection stays shown."""
        self.mode_select.options = [
            discord.SelectOption(label="Every N days", value="interval", default=(self.mode == "interval")),
            discord.SelectOption(label="Specific weekdays", value="weekly", default=(self.mode == "weekly")),
        ]
        self.interval_select.options = [
            discord.SelectOption(label=lbl, value=str(n), default=(n == self.interval))
            for n, lbl in _INTERVAL_CHOICES
        ]
        self.weekday_select.options = [
            discord.SelectOption(label=lbl, value=val, default=(int(val) in self.weekdays))
            for val, lbl in _WEEKDAY_CHOICES
        ]

    def _save_time(self, t: str) -> None:
        if self.feature_id:
            update_custom_feature(self.feature_id, post_time=t)
        else:
            set_config(self.guild_id, "quote_time", t)

    def _save_cadence(self) -> None:
        wd = ",".join(str(d) for d in sorted(self.weekdays)) if self.mode == "weekly" else None
        if self.feature_id:
            set_custom_feature_schedule(self.feature_id, self.interval, wd)
        elif self.mode == "weekly":
            set_config(self.guild_id, "quote_weekdays", wd)
        else:
            set_config(self.guild_id, "quote_weekdays", None)
            set_config(self.guild_id, "quote_interval_days", self.interval)

    def _cadence_text(self) -> str:
        if self.mode == "weekly":
            days = ", ".join(_WEEKDAY_ABBR[d] for d in sorted(self.weekdays)) if self.weekdays \
                else "*(pick weekday(s) below)*"
            return f"Weekly on {days}"
        return "Daily" if self.interval <= 1 else f"Every {self.interval} days"

    def _render(self) -> str:
        tz = get_config(self.guild_id)["timezone"] or "US/Eastern"
        return (
            f"🗓️ **Schedule: {self.target_name}**  *(draft, nothing changes until you press ✅ Save)*\n"
            f"• Frequency: **{self._cadence_text()}**\n"
            f"• Time: **{self.pending_time}** ({tz})\n\n"
            "Set the **mode** and its option below (and the time, if you like), then press **✅ Save** to apply. "
            "*(Weekday mode is how you get 'every Sunday'.)*"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This panel isn't yours. Run `/config schedule` yourself.", ephemeral=True)
            return False
        return True

    @discord.ui.select(placeholder="Mode: every N days, or specific weekdays",
                       options=[discord.SelectOption(label="Every N days", value="interval")], row=0)
    async def mode_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.mode = select.values[0]
        self._refresh_options()
        await interaction.response.edit_message(content=self._render(), view=self)

    @discord.ui.select(placeholder="Every N days (interval mode)",
                       options=[discord.SelectOption(label="Daily", value="1")], row=1)
    async def interval_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.interval = int(select.values[0])
        self.mode = "interval"
        self._refresh_options()
        await interaction.response.edit_message(content=self._render(), view=self)

    @discord.ui.select(placeholder="Weekdays (weekday mode)", min_values=1, max_values=7,
                       options=[discord.SelectOption(label="Sunday", value="6")], row=2)
    async def weekday_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.weekdays = {int(v) for v in select.values}
        self.mode = "weekly"
        self._refresh_options()
        await interaction.response.edit_message(content=self._render(), view=self)

    @discord.ui.button(label="Set time", emoji="🕐", style=discord.ButtonStyle.secondary, row=3)
    async def time_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_ScheduleTimeModal(self))

    @discord.ui.button(label="Save", emoji="✅", style=discord.ButtonStyle.success, row=3)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.mode == "weekly" and not self.weekdays:
            await interaction.response.send_message(
                "⚠️ Pick at least one weekday, or switch the mode to 'Every N days'.", ephemeral=True)
            return
        self._save_cadence()
        self._save_time(self.pending_time)
        for c in self.children:
            c.disabled = True
        tz = get_config(self.guild_id)["timezone"] or "US/Eastern"
        await interaction.response.edit_message(
            content=(f"✅ **Saved.** {self.target_name} now runs **{self._cadence_text()}** "
                     f"at **{self.pending_time}** ({tz})."),
            view=self)
        self.stop()


@config_group.command(name="schedule", description="Set how often & when the server renames (every N days or weekdays)")
@admin_only()
async def config_schedule(interaction: discord.Interaction):
    view = _ScheduleView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(view._render(), view=view, ephemeral=True)


class _CreditsView(discord.ui.View):
    """How contributors are named on cards, matchups and champion posts."""
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.guild_id  = guild_id
        cfg = get_config(guild_id)
        self.style    = credits.style_of(cfg)
        self.mentions = credits.mentions_on(cfg)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.style_btn.label = ("Names: server nickname" if self.style == "nickname"
                                else "Names: @username")
        self.mention_btn.label = f"Tag them: {'on' if self.mentions else 'off'}"
        self.mention_btn.style = (discord.ButtonStyle.success if self.mentions
                                  else discord.ButtonStyle.secondary)

    def _render(self) -> str:
        style_txt = ("**server nickname** (whatever they're called in this server)"
                     if self.style == "nickname" else
                     "**@username** (their Discord handle, the same everywhere)")
        mention_txt = ("**on**: the champion announcement pings the winner, and credits "
                       "render as mentions in bracket posts"
                       if self.mentions else
                       "**off**: credits are plain text, nobody gets pinged")
        return (
            "🙋 **Contributor credits** control how people are named when the bot credits them.\n"
            f"• **Name style**: {style_txt}\n"
            f"• **Tag them**: {mention_txt}\n\n"
            "Names are looked up fresh each time, so a nickname change shows up everywhere. "
            "Cards are images, so they always show a plain name, never a mention."
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This panel isn't yours. Run `/config credits` yourself.", ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction):
        self._sync_buttons()
        await interaction.response.edit_message(content=self._render(), view=self)

    @discord.ui.button(label="Names", style=discord.ButtonStyle.primary, emoji="🏷️")
    async def style_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.style = "username" if self.style == "nickname" else "nickname"
        await self._refresh(interaction)

    @discord.ui.button(label="Tag them", style=discord.ButtonStyle.secondary, emoji="📣")
    async def mention_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.mentions = not self.mentions
        await self._refresh(interaction)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success, emoji="✅")
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        set_config(self.guild_id, "credit_style", self.style)
        set_config(self.guild_id, "credit_mentions", 1 if self.mentions else 0)
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            content=(f"✅ **Saved.** Contributors are credited by "
                     f"**{'server nickname' if self.style == 'nickname' else '@username'}**, "
                     f"tagging **{'on' if self.mentions else 'off'}**."),
            view=self)
        self.stop()


@config_group.command(name="credits", description="How contributors are named: nickname vs username, and @tagging")
@admin_only()
async def config_credits(interaction: discord.Interaction):
    view = _CreditsView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(view._render(), view=view, ephemeral=True)


client.tree.add_command(config_group)


# ── /bracket group ────────────────────────────────────────────────────────────

bracket_group = app_commands.Group(name="bracket", description="Bracket championship", guild_only=True)


async def _post_source_instructions(guild: discord.Guild, channel_id: int) -> None:
    """Post the how-to-nominate message in a newly set best-of channel and pin it (best effort)."""
    channel = guild.get_channel(channel_id)
    if not channel:
        return
    try:
        msg = await channel.send(bestof.instructions(get_config(guild.id)))
    except discord.HTTPException:
        return
    try:
        await msg.pin()
    except discord.HTTPException:
        pass  # missing Manage Messages — leave it unpinned


async def _refresh_source_instructions(guild: discord.Guild) -> None:
    """Rewrite the pinned how-to in the best-of channel so it names the current
    reactions (best effort: skipped if it was never pinned or can't be edited)."""
    cfg = get_config(guild.id)
    channel = guild.get_channel(cfg["bracket_source_channel"]) if cfg["bracket_source_channel"] else None
    if not channel or guild.me is None:
        return
    try:
        async for msg in channel.pins(limit=50):
            if msg.author.id == guild.me.id and msg.content.startswith(bestof.INSTRUCTIONS_HEADER):
                await msg.edit(content=bestof.instructions(cfg))
                return
    except discord.HTTPException:
        pass


class _BracketChannelModal(discord.ui.Modal, title="Create bracket channel"):
    """Name and create the bracket channel (reuses one that already exists)."""
    def __init__(self, guild_id: int):
        super().__init__()
        cfg = get_config(guild_id)
        self.bracket_in = discord.ui.TextInput(
            label="Bracket channel name", required=False, max_length=90,
            default=("" if cfg["bracket_channel"] else "brackets"), placeholder="#brackets")
        self.add_item(self.bracket_in)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild.me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "⚠️ I need the **Manage Channels** permission to create channels. Grant it, or pick "
                "an existing channel with the dropdown.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        made, reused, _ = await _ensure_channels(guild, [(self.bracket_in.value, "bracket_channel", "Bracket")])
        await _channels_reply(interaction, made, reused, None, guild)


_VOTING_CHOICES = [(6, "6 hours"), (12, "12 hours"), (24, "24 hours (1 day)"),
                   (48, "48 hours (2 days)"), (72, "72 hours (3 days)"), (168, "168 hours (1 week)")]


def _fmt_duration(hours: int) -> str:
    if hours < 24:
        return f"~{hours} hour(s)"
    days = hours / 24
    return f"~{int(days)} days" if days == int(days) else f"~{days:.1f} days"


class _BracketStartView(discord.ui.View):
    """Per-run bracket launcher — where it posts, scope, size, voting, pacing & source."""
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.guild_id  = guild_id
        cfg = get_config(guild_id)
        self.scope  = f"year:{datetime.now().year}"
        self.size   = int(cfg["bracket_size"] or 8)
        self.voting = int(cfg["bracket_voting_hours"] or 24)
        self.pacing = cfg["bracket_pacing"] or "round"
        self._has_bestof  = bool(cfg["bracket_source_channel"])
        self.use_firehose = not self._has_bestof
        self._refresh_options()
        self.pacing_btn.label    = f"Pacing: {self.pacing}"
        self.source_btn.label    = self._source_label()
        self.source_btn.disabled = not self._has_bestof

    def _source_label(self) -> str:
        return "Source: all renames" if self.use_firehose else "Source: best-of"

    def _scope_label(self) -> str:
        if self.scope.startswith("season:"):
            return self.scope.split(":", 1)[1]
        year   = int(self.scope.split(":", 1)[1])
        now_y  = datetime.now().year
        tag    = " (this year)" if year == now_y else (" (last year)" if year == now_y - 1 else "")
        return f"{year}{tag}"

    def _refresh_options(self) -> None:
        """Rebuild the dropdowns' options with the current selection as default (so picks stick on re-render)."""
        now_y = datetime.now().year
        scope_opts = [
            discord.SelectOption(label=f"This year ({now_y})", value=f"year:{now_y}",
                                 default=(self.scope == f"year:{now_y}")),
            discord.SelectOption(label=f"Last year ({now_y - 1})", value=f"year:{now_y - 1}",
                                 default=(self.scope == f"year:{now_y - 1}")),
        ]
        for s in get_seasons(self.guild_id)[:23]:
            val = f'season:{s["name"]}'[:100]
            scope_opts.append(discord.SelectOption(label=f'Season: {s["name"]}'[:100], value=val,
                                                   default=(self.scope == val)))
        self.scope_select.options = scope_opts
        self.size_select.options = [discord.SelectOption(label=f"{n} names", value=str(n),
                                                         default=(n == self.size)) for n in (4, 8, 16, 32)]
        self.voting_select.options = [discord.SelectOption(label=lbl, value=str(v), default=(v == self.voting))
                                      for v, lbl in _VOTING_CHOICES]

    def _content(self) -> str:
        cfg      = get_config(self.guild_id)
        rounds   = self.size.bit_length() - 1           # log2(size) for powers of 2
        matchups = self.size - 1                         # single-elimination
        total_h  = (matchups if self.pacing == "daily" else rounds) * self.voting
        scope_label = self._scope_label()
        src  = "best-of channel (forwarded nominations)" if not self.use_firehose else "all tracked renames"
        chan = f"<#{cfg['bracket_channel']}>" if cfg["bracket_channel"] else "⚠️ *pick or create one below*"
        return (
            "🏆 **Start a bracket.** Set the options, then 🚀 **Launch**. *(Pre-filled to your last run.)*\n"
            f"• **Posts to** (where matchups and results appear): {chan}\n"
            f"• **Scope** (which renames compete): **{scope_label}**\n"
            f"• **Size** (how many names enter): **{self.size}**\n"
            f"• **Voting** (how long each matchup's poll stays open): **{self.voting}h**\n"
            f"• **Pacing**: **{self.pacing}**. *round* posts a whole round of matchups at once (faster), "
            "*daily* posts one matchup at a time (much longer)\n"
            f"• **Source**: **{src}**\n\n"
            f"⏱️ **Estimated length: {_fmt_duration(total_h)}** ({rounds} round(s), {matchups} matchup(s) "
            f"× {self.voting}h)."
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This panel isn't yours. Run `/bracket start` yourself.", ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction):
        self._refresh_options()
        await interaction.response.edit_message(content=self._content(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=_PICKABLE_CHANNEL_TYPES,
                       placeholder="Posts to: where matchups and results appear", row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        set_config(self.guild_id, "bracket_channel", select.values[0].id)
        await self._refresh(interaction)

    @discord.ui.select(placeholder="Scope: this year or a season",
                       options=[discord.SelectOption(label="This year", value="year")], row=1)
    async def scope_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.scope = select.values[0]
        await self._refresh(interaction)

    @discord.ui.select(placeholder="Size: how many names",
                       options=[discord.SelectOption(label="8 names", value="8")], row=2)
    async def size_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.size = int(select.values[0])
        await self._refresh(interaction)

    @discord.ui.select(placeholder="Voting window per matchup",
                       options=[discord.SelectOption(label="24 hours", value="24")], row=3)
    async def voting_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.voting = int(select.values[0])
        await self._refresh(interaction)

    @discord.ui.button(label="Pacing", style=discord.ButtonStyle.secondary, emoji="🗓️", row=4)
    async def pacing_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.pacing = "daily" if self.pacing == "round" else "round"
        button.label = f"Pacing: {self.pacing}"
        await self._refresh(interaction)

    @discord.ui.button(label="Source", style=discord.ButtonStyle.secondary, emoji="🔀", row=4)
    async def source_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Only togglable when a best-of channel exists (else it stays on firehose).
        self.use_firehose = not self.use_firehose
        button.label = self._source_label()
        await self._refresh(interaction)

    @discord.ui.button(label="Create channel", style=discord.ButtonStyle.primary, emoji="🏗️", row=4)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_BracketChannelModal(self.guild_id))

    @discord.ui.button(label="Launch", style=discord.ButtonStyle.success, emoji="🚀", row=4)
    async def launch_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not get_config(self.guild_id)["bracket_channel"]:
            await interaction.response.send_message(
                "⚠️ Pick or **🏗️ Create** a bracket channel first (top dropdown). That's where matchups post.",
                ephemeral=True)
            return
        for c in self.children:
            c.disabled = True
        source_label = "all renames" if self.use_firehose else "best-of channel"
        await interaction.response.edit_message(
            content=(f"🚀 **Launching:** {self._scope_label()} · {self.size} names · {self.voting}h · "
                     f"{self.pacing} · from {source_label}. Watch the bracket channel."),
            view=self)
        self.stop()
        # Remember these as the new defaults (pre-fill for next time).
        set_config(self.guild_id, "bracket_size", self.size)
        set_config(self.guild_id, "bracket_voting_hours", self.voting)
        set_config(self.guild_id, "bracket_pacing", self.pacing)
        if self.scope.startswith("season:"):
            _, msg = await start_season_bracket(
                self.guild_id, client, self.scope.split(":", 1)[1],
                size=self.size, voting_hours=self.voting, pacing=self.pacing,
                force_firehose=self.use_firehose)
        else:
            _, msg = await start_bracket(
                self.guild_id, client, int(self.scope.split(":", 1)[1]),
                size=self.size, voting_hours=self.voting, pacing=self.pacing,
                force_firehose=self.use_firehose)
        await interaction.followup.send(msg, ephemeral=True)


@bracket_group.command(name="start", description="Start a bracket: pick where it posts, scope, size, voting, pacing, source")
@admin_only()
async def bracket_start(interaction: discord.Interaction):
    view = _BracketStartView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(view._content(), view=view, ephemeral=True)


class _BracketTestView(discord.ui.View):
    """Test-bracket launcher — same channel picker as /bracket start, nothing else to choose."""
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.guild_id  = guild_id

    def _content(self) -> str:
        cfg  = get_config(self.guild_id)
        chan = f"<#{cfg['bracket_channel']}>" if cfg["bracket_channel"] else "⚠️ *pick or create one below*"
        size = int(cfg["bracket_size"] or 8)
        return (
            "🧪 **Test bracket:** a full dry run seeded from the quote channel with random scores. "
            "The real server is never renamed.\n"
            f"• **Posts to**: {chan}\n"
            f"• **Size**: {size} names · **Voting**: {cfg['bracket_voting_hours'] or 24}h "
            "*(from your saved settings, change them in `/bracket start`)*"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This panel isn't yours. Run `/bracket test` yourself.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=_PICKABLE_CHANNEL_TYPES,
                       placeholder="Posts to: where the test bracket appears", row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        set_config(self.guild_id, "bracket_channel", select.values[0].id)
        await interaction.response.edit_message(content=self._content(), view=self)

    @discord.ui.button(label="Create channel", style=discord.ButtonStyle.primary, emoji="🏗️", row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_BracketChannelModal(self.guild_id))

    @discord.ui.button(label="Run test", style=discord.ButtonStyle.success, emoji="🧪", row=1)
    async def run_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not get_config(self.guild_id)["bracket_channel"]:
            await interaction.response.send_message(
                "⚠️ Pick or **🏗️ Create** a bracket channel first. That's where the test posts.",
                ephemeral=True)
            return
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            content="🧪 **Running the test bracket.** Watch the bracket channel.", view=self)
        self.stop()
        _, msg = await start_test_bracket(self.guild_id, client)
        await interaction.followup.send(msg, ephemeral=True)


@bracket_group.command(name="test", description="Start a test bracket from the quote channel (random scores)")
@admin_only()
async def bracket_test(interaction: discord.Interaction):
    view = _BracketTestView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(view._content(), view=view, ephemeral=True)


@bracket_group.command(name="forceadvance", description="Tally current polls now and advance the bracket")
@admin_only()
async def bracket_forceadvance(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    _, msg = await force_bracket_advance(interaction.guild_id, client)
    await interaction.followup.send(msg, ephemeral=True)


@bracket_group.command(name="status", description="Show the current bracket's round, pacing & progress")
@admin_only()
async def bracket_status(interaction: discord.Interaction):
    await interaction.response.send_message(get_bracket_status_text(interaction.guild_id), ephemeral=True)


@bracket_group.command(name="history", description="Past bracket champions for this server")
async def bracket_history(interaction: discord.Interaction):
    rows = get_bracket_history(interaction.guild_id)
    if not rows:
        await interaction.response.send_message(
            "🏆 No completed brackets yet. Run one with `/bracket start`.", ephemeral=True)
        return
    cfg   = get_config(interaction.guild_id)
    lines = ["🏆 **Hall of Champions**"]
    for r in rows:
        label = r["label"] or str(r["year"])
        date  = (r["created_at"] or "")[:10]
        champ = r["champion_quote"]
        if champ:
            name = credits.resolve_name(client, interaction.guild_id, r["champion_uid"],
                                        r["champion_user"], credits.style_of(cfg))
            who = f" by *{name}*" if (r["champion_user"] or r["champion_uid"]) else ""
            lines.append(f'• **{label}** ({date}): "{champ}"{who}')
        else:
            lines.append(f"• **{label}** ({date}): *champion not recorded*")
    await interaction.response.send_message(pack_lines(lines), ephemeral=True)


@bracket_group.command(name="cancel", description="Delete the active bracket")
@admin_only()
async def bracket_cancel(interaction: discord.Interaction):
    bracket = get_active_bracket(interaction.guild_id)
    if not bracket:
        await interaction.response.send_message("⚠️ No active bracket to cancel.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    cancel_bracket(bracket["id"])
    msg = "🗑️ Active bracket cancelled and removed."
    # A real bracket may have changed the server name and icon mid-run; put them back.
    if bracket["year"] != 0:
        restored, icon_restored = await restore_pre_bracket_server(client, interaction.guild_id)
        if restored and icon_restored:
            msg += f"\nServer name restored to **{restored}**, and the server icon put back."
        elif restored:
            msg += f"\nServer name restored to **{restored}**."
        elif icon_restored:
            msg += "\nServer icon put back."
    await interaction.followup.send(msg, ephemeral=True)


client.tree.add_command(bracket_group)


# ── /season — named date ranges for brackets (guided panel) ───────────────────

def _season_panel_text(guild_id: int) -> str:
    seasons = get_seasons(guild_id)
    if seasons:
        body = "\n".join(f'• **{s["name"]}**: {s["start_at"][:10]} to {s["end_at"][:10]}' for s in seasons)
    else:
        body = "*No seasons defined yet.*"
    return (
        "📅 **Seasons** are named date windows you can seed a bracket from (a month, a holiday, etc.).\n\n"
        f"{body}\n\n"
        "Use **➕ Add season** to define one, or the dropdown to remove one. "
        "Then pick it as the scope in `/bracket start`."
    )


class _SeasonModal(discord.ui.Modal, title="Add a season"):
    start_in = discord.ui.TextInput(label="Start date (YYYY-MM-DD)", placeholder="2026-10-01", max_length=10)
    end_in   = discord.ui.TextInput(label="End date (YYYY-MM-DD)", placeholder="2026-10-31", max_length=10)
    name_in  = discord.ui.TextInput(label="Season name", placeholder="Halloween 2026", max_length=80)

    def __init__(self, view: "_SeasonView"):
        super().__init__()
        self._view = view

    async def on_submit(self, interaction: discord.Interaction):
        gid  = interaction.guild_id
        name = self.name_in.value.strip()
        cfg  = get_config(gid)
        try:
            tz = pytz.timezone(cfg["timezone"] or "US/Eastern")
        except pytz.exceptions.UnknownTimeZoneError:
            tz = pytz.timezone("US/Eastern")
        try:
            start_utc, end_utc = _parse_season_dates(self.start_in.value, self.end_in.value, tz)
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Invalid dates. Use `YYYY-MM-DD` for both, and make sure the end is on/after the start.",
                ephemeral=True)
            return
        if add_season(gid, name, start_utc, end_utc):
            await interaction.response.edit_message(
                content=_season_panel_text(gid), view=_SeasonView(self._view.author_id, gid))
        else:
            await interaction.response.send_message(
                f'⚠️ A season named "{name}" already exists.', ephemeral=True)


class _SeasonView(discord.ui.View):
    """Manage seasons: list, remove via dropdown, add via a modal form."""
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.guild_id  = guild_id
        seasons = get_seasons(guild_id)
        if seasons:
            self.remove_select.options = [
                discord.SelectOption(label=s["name"][:100], value=s["name"][:100],
                                     description=f'{s["start_at"][:10]} → {s["end_at"][:10]}')
                for s in seasons[:25]
            ]
        else:
            self.remove_select.disabled = True
            self.remove_select.placeholder = "No seasons to remove yet"
            self.remove_select.options = [discord.SelectOption(label="(none)", value="__none__")]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This panel isn't yours. Run `/season` yourself.", ephemeral=True)
            return False
        return True

    @discord.ui.select(placeholder="Remove a season…",
                       options=[discord.SelectOption(label="(none)", value="__none__")], row=0)
    async def remove_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        val = select.values[0]
        if val == "__none__":
            await interaction.response.defer()
            return
        remove_season(self.guild_id, val)
        await interaction.response.edit_message(
            content=_season_panel_text(self.guild_id), view=_SeasonView(self.author_id, self.guild_id))

    @discord.ui.button(label="Add season", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_SeasonModal(self))


@client.tree.command(name="season", description="Manage bracket seasons (named date windows)")
@app_commands.guild_only()
@admin_only()
async def season_cmd(interaction: discord.Interaction):
    view = _SeasonView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(
        _season_panel_text(interaction.guild_id), view=view, ephemeral=True)


# ── /feature group — admin-defined recurring posts ("X of the day", weekly, …) ─

feature_group = app_commands.Group(
    name="feature", description="Custom recurring posts (meme of the day, weekly critter, …)", guild_only=True)


_ACCESS_LABELS = {"admin": "admin", "everyone": "all", "roles": "roles"}


def _feature_cadence(f) -> str:
    """Compact cadence label for /feature list."""
    wd = (f["weekdays"] or "").strip()
    if wd:
        days = [_WEEKDAY_ABBR[int(x)] for x in wd.split(",") if x.strip().isdigit() and 0 <= int(x) <= 6]
        return ", ".join(days) if days else "daily"
    n = f["interval_days"] or 1
    return "daily" if n <= 1 else f"every {n}d"


def _feature_summary(f) -> str:
    src  = f"<#{f['source_channel']}>"
    dst  = f"<#{f['post_channel']}>"
    flag = "🟢" if f["enabled"] else "⚪"
    emo  = (f["emoji"] + " ") if f["emoji"] else ""
    cmd  = f"`/{f['command']}`" if f["command"] else "`(no command)`"
    acc  = _ACCESS_LABELS.get(f['run_access'] or 'admin', 'admin')
    return (f"{flag} {cmd}: {emo}**{f['name']}** · `{f['content_type']}` · "
            f"{src} to {dst} · {f['post_time']} ({_feature_cadence(f)}) · run: {acc}")


def _resolve_command_slug(guild_id: int, raw: Optional[str], current_name: Optional[str] = None,
                          required: bool = False):
    """
    Validate a requested command slug. Returns (slug|None, error|None).
    Empty/None raw → (None, error) if *required*, else (None, None).
    """
    if not raw or not raw.strip():
        return None, ("A command is required. Pick a short one like `meme`." if required else None)
    slug = _normalize_command_slug(raw)
    if slug is None:
        return None, ("Command name must be 1 to 32 chars of lowercase letters, numbers, `-`, or `_`, "
                      "and can't be a reserved name (help, feature, bracket, and so on).")
    existing = get_custom_feature_by_command(guild_id, slug)
    if existing and (current_name is None or existing["name"].lower() != current_name.lower()):
        return None, f"`/{slug}` is already used by **{existing['name']}**. Pick another."
    return slug, None


def _access_from_choice(access: str, role):
    """Map a /feature access|add choice to (run_access, run_roles, error)."""
    if access == "role":
        if role is None:
            return None, None, "Pick a **role** when access is `role`."
        return "roles", str(role.id), None
    if access == "everyone":
        return "everyone", None, None
    return "admin", None, None


def _create_daily_feature(guild_id: int, name: str, emoji: str | None, ctype: str,
                          source_id: int, dest_id: int, time: str,
                          command: str | None = None, run_access: str = "admin",
                          run_roles: str | None = None) -> tuple[bool, str]:
    """
    Validate inputs and create a custom feature. Returns (ok, message). Shared by
    the guided `/feature setup` flow (its final modal) — one place for the rules.
    The caller syncs guild commands when *command* is set.
    """
    name = (name or "").strip()
    if not name:
        return False, "⚠️ Name can't be empty."
    if not _valid_hhmm(time):
        return False, "⚠️ Time must be `H:MM` or `HH:MM` (24-hour), e.g. `12:00`."
    if count_custom_features(guild_id) >= _MAX_CUSTOM_FEATURES:
        return False, f"⚠️ You've reached the limit of {_MAX_CUSTOM_FEATURES} features. Remove one first."
    if add_custom_feature(guild_id, name, (emoji or None), ctype, source_id, dest_id, time,
                          command=command, run_access=run_access, run_roles=run_roles):
        return True, (f"✅ **{name}** created ({_CUSTOM_TYPE_HELP[ctype]}): <#{source_id}> → <#{dest_id}> "
                      f"daily at `{time}`.\nMembers can run it with `/{command}`; dry-run it with "
                      f"`/preview {command}`. Set who can use it with `/feature access`.")
    return False, f'⚠️ A feature named "{name}" already exists. Remove it (`/feature remove`) or pick another name.'


# ── Guided /feature setup (channel pickers + type dropdown + a name/time form) ───

_TYPE_SELECT_OPTIONS = [
    discord.SelectOption(label="Media: memes, gifs, images, videos", value="media", emoji="🖼️"),
    discord.SelectOption(label="Link: any web link", value="link", emoji="🔗"),
    discord.SelectOption(label="Music: YouTube, Spotify, SoundCloud", value="music", emoji="🎵"),
    discord.SelectOption(label="Text: a line of text", value="text", emoji="💬"),
]


class _DailyNameModal(discord.ui.Modal, title="Name your feature"):
    """Final step of /feature setup — name, then a required command, time, optional emoji."""
    name_in    = discord.ui.TextInput(label="Name", placeholder="Meme of the Day", max_length=80)
    command_in = discord.ui.TextInput(label="Command (required), e.g. meme for /meme",
                                      max_length=32, placeholder="meme")
    time_in    = discord.ui.TextInput(label="Time (24-hour H:MM, server timezone)", placeholder="12:00", max_length=5)
    emoji_in   = discord.ui.TextInput(label="Emoji (optional)", required=False, max_length=8, placeholder="🖼️")

    def __init__(self, view: "_DailySetupView"):
        super().__init__()
        self._view = view

    async def on_submit(self, interaction: discord.Interaction):
        slug, err = _resolve_command_slug(interaction.guild_id, self.command_in.value, required=True)
        if err:
            await interaction.response.send_message(f"⚠️ {err}", ephemeral=True)
            return
        ok, msg = _create_daily_feature(
            interaction.guild_id, self.name_in.value, self.emoji_in.value,
            self._view.ctype, self._view.source_id, self._view.dest_id, self.time_in.value,
            command=slug,
        )
        if ok:
            await sync_guild_feature_commands(interaction.guild_id)
        await interaction.response.send_message(msg, ephemeral=True)


class _DailySetupView(discord.ui.View):
    """Ephemeral panel: source picker, destination picker, type dropdown, create button."""
    def __init__(self, author_id: int):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.source_id: Optional[int] = None
        self.dest_id:   Optional[int] = None
        self.ctype:     Optional[str] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This setup panel isn't yours. Run `/feature setup` yourself.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=_PICKABLE_CHANNEL_TYPES,
                       placeholder="1) Source: the channel to pick from", row=0)
    async def source_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.source_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=_PICKABLE_CHANNEL_TYPES,
                       placeholder="2) Destination: where to post it", row=1)
    async def dest_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.dest_id = select.values[0].id
        await interaction.response.defer()

    @discord.ui.select(placeholder="3) Type: what to pick", options=_TYPE_SELECT_OPTIONS, row=2)
    async def type_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.ctype = select.values[0]
        await interaction.response.defer()

    @discord.ui.button(label="Name it & create", style=discord.ButtonStyle.success, emoji="✅", row=3)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        missing = [label for label, val in
                   (("source", self.source_id), ("destination", self.dest_id), ("type", self.ctype)) if not val]
        if missing:
            await interaction.response.send_message(
                f"⚠️ Pick **{', '.join(missing)}** above first, then hit create.", ephemeral=True)
            return
        await interaction.response.send_modal(_DailyNameModal(self))


@feature_group.command(name="setup", description="Guided, step-by-step setup for a custom feature")
@admin_only()
async def feature_setup(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🛠️ **New feature.** Pick a **source** channel, a **destination**, and a **type** below, "
        "then hit **Name it & create** to set the name, time, emoji, and (optionally) a slash command "
        "like `/meme`. Set who can use that command afterward with `/feature access`.",
        view=_DailySetupView(interaction.user.id), ephemeral=True)


# (The old /feature add one-liner was removed: the guided /feature setup panel
#  collects everything it did — name, command, type, channels, time, emoji —
#  except access/role, which has its own command, /feature access.)


async def _feature_slug_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest this guild's feature command slugs."""
    cur = (current or "").lower()
    slugs = [f["command"] for f in get_custom_features(interaction.guild_id) if f["command"]]
    return [app_commands.Choice(name=s, value=s) for s in slugs if cur in s.lower()][:25]


@feature_group.command(name="edit", description="Change a feature's channels, time, type, name, or emoji")
@app_commands.describe(
    command="The feature's command, e.g. meme",
    name="New display name",
    type="New content type",
    source="New channel to pick from",
    destination="New channel to post into",
    time="New post time, 24-hour H:MM",
    emoji="New emoji prefix",
)
@app_commands.autocomplete(command=_feature_slug_autocomplete)
@admin_only()
async def feature_edit(interaction: discord.Interaction, command: str,
                     name: Optional[str] = None,
                     type: Optional[Literal["media", "link", "music", "text"]] = None,
                     source: Optional[Union[discord.TextChannel, discord.Thread]] = None,
                     destination: Optional[Union[discord.TextChannel, discord.Thread]] = None,
                     time: Optional[str] = None,
                     emoji: Optional[str] = None):
    feat = get_custom_feature_by_command(interaction.guild_id, command.strip().lower())
    if not feat:
        await interaction.response.send_message(
            f'⚠️ No feature with command `/{command}`. See `/feature list`.', ephemeral=True)
        return
    if time is not None and not _valid_hhmm(time):
        await interaction.response.send_message(
            "⚠️ Time must be `H:MM` or `HH:MM` (24-hour), e.g. `12:00`.", ephemeral=True)
        return
    fields = {}
    if name is not None:        fields["name"] = name.strip()
    if type is not None:        fields["content_type"] = type
    if source is not None:      fields["source_channel"] = source.id
    if destination is not None: fields["post_channel"] = destination.id
    if time is not None:        fields["post_time"] = time
    if emoji is not None:       fields["emoji"] = emoji.strip()
    if not fields:
        await interaction.response.send_message(
            "⚠️ Nothing to change. Set at least one field (e.g. `destination`).", ephemeral=True)
        return
    if not update_custom_feature(feat["id"], **fields):
        await interaction.response.send_message(
            f'⚠️ Another feature is already named "{fields.get("name")}". Pick a different name.', ephemeral=True)
        return
    # The /command's description embeds the display name, so refresh it on a rename.
    if "name" in fields:
        await sync_guild_feature_commands(interaction.guild_id)
    updated = get_custom_feature_by_command(interaction.guild_id, feat["command"])
    await interaction.response.send_message(
        f"✅ Updated `/{updated['command']}`.\n{_feature_summary(updated)}", ephemeral=True)


@feature_group.command(name="schedule", description="Set a feature's cadence (every N days or weekdays) & time")
@app_commands.describe(command="The feature's command slug")
@app_commands.autocomplete(command=_feature_slug_autocomplete)
@admin_only()
async def feature_schedule(interaction: discord.Interaction, command: str):
    feat = get_custom_feature_by_command(interaction.guild_id, command.strip().lower())
    if not feat:
        await interaction.response.send_message(
            f"⚠️ No feature with command `/{command}`. See `/feature list`.", ephemeral=True)
        return
    view = _ScheduleView(interaction.user.id, interaction.guild_id, feature=feat)
    await interaction.response.send_message(view._render(), view=view, ephemeral=True)


@feature_group.command(name="list", description="List this server's custom features")
@admin_only()
async def feature_list(interaction: discord.Interaction):
    feats = get_custom_features(interaction.guild_id)
    if not feats:
        await interaction.response.send_message(
            "No custom features yet. Create one with `/feature setup`.", ephemeral=True)
        return
    lines = ["**Custom features** (run on demand with each `/command`):"] + [_feature_summary(f) for f in feats]
    await interaction.response.send_message(pack_lines(lines), ephemeral=True)


@feature_group.command(name="remove", description="Delete a custom feature (by its command)")
@app_commands.describe(command="The feature's command, e.g. meme")
@app_commands.autocomplete(command=_feature_slug_autocomplete)
@admin_only()
async def feature_remove(interaction: discord.Interaction, command: str):
    feat = get_custom_feature_by_command(interaction.guild_id, command.strip().lower())
    if not feat:
        await interaction.response.send_message(
            f'⚠️ No feature with command `/{command}`. See `/feature list`.', ephemeral=True)
        return
    remove_custom_feature(interaction.guild_id, feat["name"])
    await sync_guild_feature_commands(interaction.guild_id)
    await interaction.response.send_message(
        f"🗑️ **{feat['name']}** (`/{feat['command']}`) removed.", ephemeral=True)


@feature_group.command(name="access", description="Set who can run a feature's command")
@app_commands.describe(command="The feature's command, e.g. meme", access="Who may run it",
                       role="Role (when access is 'role')")
@app_commands.autocomplete(command=_feature_slug_autocomplete)
@admin_only()
async def feature_access(interaction: discord.Interaction, command: str,
                       access: Literal["admin", "everyone", "role"],
                       role: Optional[discord.Role] = None):
    feat = get_custom_feature_by_command(interaction.guild_id, command.strip().lower())
    if not feat:
        await interaction.response.send_message(
            f'⚠️ No feature with command `/{command}`. See `/feature list`.', ephemeral=True)
        return
    run_access, run_roles, aerr = _access_from_choice(access, role)
    if aerr:
        await interaction.response.send_message(f"⚠️ {aerr}", ephemeral=True)
        return
    set_custom_feature_access(interaction.guild_id, feat["name"], run_access, run_roles)
    # No dict literal here: its values would all evaluate eagerly, and
    # role.mention crashes when access is admin/everyone (role is None).
    if run_access == "roles":
        who = f"{role.mention} and admins"
    elif run_access == "everyone":
        who = "anyone"
    else:
        who = "admins only"
    await interaction.response.send_message(
        f"✅ `/{feat['command']}` can now be run by {who}.", ephemeral=True)


@feature_group.command(name="toggle", description="Pause or resume a custom feature")
@app_commands.describe(command="The feature's command, e.g. meme", enabled="Turn it on or off")
@app_commands.autocomplete(command=_feature_slug_autocomplete)
@admin_only()
async def feature_toggle(interaction: discord.Interaction, command: str, enabled: bool):
    feat = get_custom_feature_by_command(interaction.guild_id, command.strip().lower())
    if not feat:
        await interaction.response.send_message(
            f'⚠️ No feature with command `/{command}`. See `/feature list`.', ephemeral=True)
        return
    set_custom_feature_enabled(interaction.guild_id, feat["name"], enabled)
    await interaction.response.send_message(
        f"✅ **{feat['name']}** (`/{feat['command']}`) {'enabled' if enabled else 'paused'}.", ephemeral=True)


client.tree.add_command(feature_group)


# ── /admin group (Manage Server only) ─────────────────────────────────────────

admin_group = app_commands.Group(name="admin", description="Bot-admin roster (Manage Server only)", guild_only=True)


@admin_group.command(name="add", description="Grant a user bot-admin access")
@app_commands.describe(user="Member to grant bot-admin access")
@manager_only()
async def admin_add(interaction: discord.Interaction, user: discord.Member):
    if add_bot_admin(interaction.guild_id, user.id, interaction.user.id):
        await interaction.response.send_message(
            f"✅ **{user.display_name}** is now a bot-admin and can use admin commands.", ephemeral=True)
    else:
        await interaction.response.send_message(
            f"ℹ️ **{user.display_name}** is already a bot-admin.", ephemeral=True)


@admin_group.command(name="remove", description="Revoke a user's bot-admin access")
@app_commands.describe(user="Member to revoke bot-admin access from")
@manager_only()
async def admin_remove(interaction: discord.Interaction, user: discord.Member):
    if remove_bot_admin(interaction.guild_id, user.id):
        await interaction.response.send_message(
            f"✅ **{user.display_name}** is no longer a bot-admin.", ephemeral=True)
    else:
        await interaction.response.send_message(
            f"ℹ️ **{user.display_name}** wasn't a bot-admin.", ephemeral=True)


@admin_group.command(name="list", description="List current bot-admins")
@manager_only()
async def admin_list(interaction: discord.Interaction):
    admin_ids = get_bot_admins(interaction.guild_id)
    if not admin_ids:
        await interaction.response.send_message(
            "No bot-admins configured. Anyone with **Manage Server** already has admin access.", ephemeral=True)
        return
    lines = ["**Bot Admins** *(in addition to Manage Server holders)*:"]
    for uid in admin_ids:
        member = interaction.guild.get_member(uid)
        lines.append(f"• {member.display_name if member else f'User {uid}'} (`{uid}`)")
    await interaction.response.send_message(pack_lines(lines), ephemeral=True)


class _ResetConfirmView(discord.ui.View):
    """Two-step confirmation for the destructive /admin reset."""
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=60)
        self.author_id = author_id
        self.guild_id  = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This confirmation isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Permanently delete everything", style=discord.ButtonStyle.danger, emoji="🛑")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        reset_guild(self.guild_id)
        await sync_guild_feature_commands(self.guild_id)  # remove the wiped features' /commands
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            content=("🗑️ **Done.** Every bit of this server's data was wiped. It's back to a fresh "
                     "install. Run `/setup` to reconfigure."),
            view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(content="✅ Cancelled. Nothing was changed.", view=self)
        self.stop()


@admin_group.command(name="reset", description="⚠️ Permanently wipe ALL of this server's bot data (cannot be undone)")
@manager_only()
async def admin_reset(interaction: discord.Interaction):
    view = _ResetConfirmView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(
        "🛑 **STOP. This is permanent and cannot be undone.**\n"
        "It **irreversibly deletes everything** Moniker stores for this server:\n"
        "• all `/config` settings, schedule, and channels\n"
        "• every custom `/feature` (and its slash command)\n"
        "• all brackets, seasons, and bracket history\n"
        "• all tracked rename posts, forward nominations, and pick history\n"
        "• the bot-admin roster\n\n"
        "There is **no undo and no way to recover this** once you confirm. The server drops "
        "back to a fresh install, exactly as if Moniker had never been set up.\n"
        "Only continue if you are absolutely certain.",
        view=view, ephemeral=True)


client.tree.add_command(admin_group)


# ── Top-level commands ────────────────────────────────────────────────────────

@client.tree.command(name="help", description="Show the command reference")
@app_commands.guild_only()
async def help_cmd(interaction: discord.Interaction):
    is_admin, is_manager = _perms(interaction)
    await interaction.response.send_message(embed=build_help_embed(is_admin, is_manager), ephemeral=True)


_SETUP_CATEGORY = "Server Renamer"


def _normalize_channel_name(raw: str) -> str:
    """Approximate Discord's text-channel naming so we can match an existing channel by name."""
    return raw.strip().lstrip("#").lower().replace(" ", "-")


async def _ensure_channels(guild: discord.Guild, wanted) -> tuple[list, list, int | None]:
    """
    For each (raw_name, config_field, label) in *wanted*: reuse a matching channel or
    create it under the setup category, and save it to config. Blank names are skipped.
    Returns (created_lines, reused_lines, best_of_channel_id_or_None).
    """
    category = discord.utils.get(guild.categories, name=_SETUP_CATEGORY)
    if category is None and any(v.strip() for v, _, _ in wanted):
        try:
            category = await guild.create_category(_SETUP_CATEGORY)
        except discord.HTTPException:
            category = None

    made, reused, best_id = [], [], None
    for raw, field, label in wanted:
        name = _normalize_channel_name(raw)
        if not name:
            continue
        channel = discord.utils.get(guild.text_channels, name=name)
        if channel:
            reused.append(f"{label}: {channel.mention}")
        else:
            try:
                channel = await guild.create_text_channel(name, category=category)
            except discord.HTTPException:
                continue
            made.append(f"{label}: {channel.mention}")
        set_config(guild.id, field, channel.id)
        if field == "bracket_source_channel":
            best_id = channel.id
    return made, reused, best_id


async def _channels_reply(interaction: discord.Interaction, made, reused, best_id, guild):
    """Shared summary + best-of pin for the channel-creation modals (already deferred)."""
    if best_id:
        await _post_source_instructions(guild, best_id)
    if not made and not reused:
        await interaction.followup.send("Nothing to create. All fields were left blank.", ephemeral=True)
        return
    lines = ["✅ **Channels ready.**"]
    if made:   lines.append("Created: " + " · ".join(made))
    if reused: lines.append("Reused existing: " + " · ".join(reused))
    await interaction.followup.send("\n".join(lines), ephemeral=True)


class _CreateChannelsModal(discord.ui.Modal, title="Create channels"):
    """Name and create the setup channels (quote/icon/post + optional best-of) for a fresh server."""
    def __init__(self, guild_id: int):
        super().__init__()
        cfg = get_config(guild_id)

        def mk(label, field, default):
            ti = discord.ui.TextInput(label=label, required=False, max_length=90,
                                      default=("" if cfg[field] else default), placeholder=f"#{default}")
            self.add_item(ti)
            return ti

        self.quote_in  = mk("Quote channel name", "quote_channel", "quotes")
        self.icon_in   = mk("Icon channel name", "icon_channel", "icons")
        self.post_in   = mk("Rename/post channel name", "post_channel", "renames")
        self.bestof_in = mk("Best-of channel name (optional)", "bracket_source_channel", "best-of")

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild.me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "⚠️ I need the **Manage Channels** permission to create channels. Grant it (re-invite with "
                "the updated link), or pick existing channels with the dropdowns.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        made, reused, best_id = await _ensure_channels(guild, [
            (self.quote_in.value,  "quote_channel",          "Quote"),
            (self.icon_in.value,   "icon_channel",           "Icon"),
            (self.post_in.value,   "post_channel",           "Post/rename"),
            (self.bestof_in.value, "bracket_source_channel", "Best-of"),
        ])
        await _channels_reply(interaction, made, reused, best_id, guild)


# ── Guided /setup wizard (Channels → Timezone → Schedule → Done) ───────────────

_WIZARD_STEPS = ["channels", "timezone", "schedule", "done"]


class _SetupWizardView(discord.ui.View):
    """
    Stepped first-run setup in a single self-editing message. Channels and timezone
    apply as you pick; the schedule (cadence + time) is drafted and applied on Finish.
    """
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=600)
        self.author_id = author_id
        self.guild_id  = guild_id
        self.step = 0
        cfg = get_config(guild_id)
        wd = (cfg["quote_weekdays"] or "").strip()
        self.mode         = "weekly" if wd else "interval"
        self.interval     = cfg["quote_interval_days"] or 1
        self.weekdays     = {int(x) for x in wd.split(",") if x.strip().isdigit()} if wd else set()
        self.pending_time = cfg["quote_time"] or "4:00"
        self.pending_tz   = cfg["timezone"] or "US/Eastern"
        self.blocklist    = bool(cfg["blocklist_enabled"])
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup isn't yours. Run `/setup` yourself.", ephemeral=True)
            return False
        return True

    def _cadence_text(self) -> str:
        if self.mode == "weekly":
            days = ", ".join(_WEEKDAY_ABBR[d] for d in sorted(self.weekdays)) if self.weekdays else "*(pick weekday(s))*"
            return f"Weekly on {days}"
        return "Daily" if self.interval <= 1 else f"Every {self.interval} days"

    def _content(self) -> str:
        cfg = get_config(self.guild_id)
        def m(cid): return f"<#{cid}>" if cid else "*not set*"
        step = _WIZARD_STEPS[self.step]
        if step == "channels":
            body = ("**Step 1 of 3: Channels**\n"
                    f"• Quote: {m(cfg['quote_channel'])}\n"
                    f"• Icon: {m(cfg['icon_channel'])}\n"
                    f"• Post/rename: {m(cfg['post_channel'])}  *(turns on bracket tracking)*\n"
                    f"• Best-of *(optional)*: {m(cfg['bracket_source_channel'])}  "
                    "*(members forward favorite renames here for bracket seeding)*\n\n"
                    "Pick existing channels, or **🏗️ Create channels** to make them, then **Next ▶**.")
        elif step == "timezone":
            body = ("**Step 2 of 3: Timezone**\n"
                    f"• Current: **{self.pending_tz}**\n\n"
                    "Pick your timezone (the daily rename time is in this zone), then **Next ▶**.")
        elif step == "schedule":
            body = ("**Step 3 of 3: Schedule** *(draft, applied when you press Finish)*\n"
                    f"• Frequency: **{self._cadence_text()}**\n"
                    f"• Time: **{self.pending_time}** ({self.pending_tz})\n"
                    f"• Slur blocklist: **{'on' if self.blocklist else 'off'}** "
                    "*(skips quotes with slurs/hate terms so the server name stays safe)*\n\n"
                    "Set how often and when the server renames, then **✅ Finish**. "
                    "*(Weekday mode is how you get 'every Sunday'.)*")
        else:
            style = ("server nickname" if credits.style_of(cfg) == "nickname" else "@username")
            tagging = "with pings" if credits.mentions_on(cfg) else "no pings"
            body = ("🎉 **Setup complete!**\n"
                    f"• Quote {m(cfg['quote_channel'])} · Icon {m(cfg['icon_channel'])} · Post {m(cfg['post_channel'])}\n"
                    f"• Renames **{self._cadence_text()}** at **{self.pending_time}** ({self.pending_tz})\n"
                    f"• Contributors credited by **{style}**, {tagging} (change with `/config credits`)\n"
                    f"• Slur blocklist **{'on' if cfg['blocklist_enabled'] else 'off'}** "
                    "(add words with `/config blocklist`)\n\n"
                    "Optional next steps: `/bracket start` (run a name bracket) · `/feature setup` "
                    "(an 'X of the day') · `/showconfig` to review · `/help` for everything.")
        return "🛠️ **Server setup**\n\n" + body

    # ── component building per step ───────────────────────────────────────────
    def _rebuild(self) -> None:
        self.clear_items()
        step = _WIZARD_STEPS[self.step]
        if step == "channels":
            for field, ph in (("quote_channel", "Quote channel: where members post quotes"),
                              ("icon_channel", "Icon channel: where members post icon images"),
                              ("post_channel", "Post channel: daily rename cards (tracked for brackets)"),
                              ("bracket_source_channel", "Best-of channel: forward favorite renames here (optional)")):
                sel = discord.ui.ChannelSelect(channel_types=_PICKABLE_CHANNEL_TYPES, placeholder=ph)
                sel.callback = self._channel_cb(sel, field)
                self.add_item(sel)
            self._button("Create channels", "🏗️", discord.ButtonStyle.primary, self._cb_create)
            self._button("Next ▶", None, discord.ButtonStyle.success, self._cb_next)
        elif step == "timezone":
            tz = discord.ui.Select(placeholder="Timezone", options=[
                discord.SelectOption(label=z, value=z, default=(z == self.pending_tz)) for z in _COMMON_TIMEZONES])
            tz.callback = self._tz_cb(tz)
            self.add_item(tz)
            self._button("◀ Back", None, discord.ButtonStyle.secondary, self._cb_back)
            self._button("Next ▶", None, discord.ButtonStyle.success, self._cb_next)
        elif step == "schedule":
            self._add_schedule_selects()
            self._button("Set time", "🕐", discord.ButtonStyle.secondary, self._cb_set_time)
            self._button(f"Blocklist: {'on' if self.blocklist else 'off'}", "🛡️",
                         discord.ButtonStyle.success if self.blocklist else discord.ButtonStyle.secondary,
                         self._cb_blocklist)
            self._button("◀ Back", None, discord.ButtonStyle.secondary, self._cb_back)
            self._button("Finish ✅", None, discord.ButtonStyle.success, self._cb_finish)

    def _button(self, label, emoji, style, cb):
        b = discord.ui.Button(label=label, emoji=emoji, style=style)
        b.callback = cb
        self.add_item(b)

    def _add_schedule_selects(self):
        mode = discord.ui.Select(placeholder="Mode: every N days, or specific weekdays", options=[
            discord.SelectOption(label="Every N days", value="interval", default=(self.mode == "interval")),
            discord.SelectOption(label="Specific weekdays", value="weekly", default=(self.mode == "weekly"))])
        mode.callback = self._mode_cb(mode)
        self.add_item(mode)
        iv = discord.ui.Select(placeholder="Every N days (interval mode)", options=[
            discord.SelectOption(label=lbl, value=str(n), default=(n == self.interval)) for n, lbl in _INTERVAL_CHOICES])
        iv.callback = self._interval_cb(iv)
        self.add_item(iv)
        wd = discord.ui.Select(placeholder="Weekdays (weekday mode)", min_values=1, max_values=7, options=[
            discord.SelectOption(label=lbl, value=val, default=(int(val) in self.weekdays)) for val, lbl in _WEEKDAY_CHOICES])
        wd.callback = self._weekday_cb(wd)
        self.add_item(wd)

    # ── callbacks ──────────────────────────────────────────────────────────────
    def _channel_cb(self, select, field):
        async def cb(interaction):
            new_id = select.values[0].id
            old_id = get_config(self.guild_id)[field]
            set_config(self.guild_id, field, new_id)
            await interaction.response.edit_message(content=self._content(), view=self)
            if field == "bracket_source_channel" and new_id != old_id:
                await _post_source_instructions(interaction.guild, new_id)
        return cb

    def _tz_cb(self, select):
        async def cb(interaction):
            self.pending_tz = select.values[0]
            set_config(self.guild_id, "timezone", self.pending_tz)
            self._rebuild()
            await interaction.response.edit_message(content=self._content(), view=self)
        return cb

    def _mode_cb(self, select):
        async def cb(interaction):
            self.mode = select.values[0]
            self._rebuild()
            await interaction.response.edit_message(content=self._content(), view=self)
        return cb

    def _interval_cb(self, select):
        async def cb(interaction):
            self.interval = int(select.values[0]); self.mode = "interval"
            self._rebuild()
            await interaction.response.edit_message(content=self._content(), view=self)
        return cb

    def _weekday_cb(self, select):
        async def cb(interaction):
            self.weekdays = {int(v) for v in select.values}; self.mode = "weekly"
            self._rebuild()
            await interaction.response.edit_message(content=self._content(), view=self)
        return cb

    async def _cb_next(self, interaction):
        self.step += 1
        self._rebuild()
        await interaction.response.edit_message(content=self._content(), view=self)

    async def _cb_back(self, interaction):
        self.step -= 1
        self._rebuild()
        await interaction.response.edit_message(content=self._content(), view=self)

    async def _cb_create(self, interaction):
        await interaction.response.send_modal(_CreateChannelsModal(self.guild_id))

    async def _cb_set_time(self, interaction):
        await interaction.response.send_modal(_WizardTimeModal(self))

    async def _cb_blocklist(self, interaction):
        self.blocklist = not self.blocklist
        self._rebuild()
        await interaction.response.edit_message(content=self._content(), view=self)

    async def _cb_finish(self, interaction):
        if self.mode == "weekly" and not self.weekdays:
            await interaction.response.send_message(
                "⚠️ Pick at least one weekday, or switch the mode to 'Every N days'.", ephemeral=True)
            return
        if self.mode == "weekly":
            set_config(self.guild_id, "quote_weekdays", ",".join(str(d) for d in sorted(self.weekdays)))
        else:
            set_config(self.guild_id, "quote_weekdays", None)
            set_config(self.guild_id, "quote_interval_days", self.interval)
        set_config(self.guild_id, "quote_time", self.pending_time)
        set_config(self.guild_id, "blocklist_enabled", 1 if self.blocklist else 0)
        self.step = _WIZARD_STEPS.index("done")
        self.clear_items()
        await interaction.response.edit_message(content=self._content(), view=self)
        self.stop()


class _WizardTimeModal(discord.ui.Modal, title="Set the rename time"):
    time_in = discord.ui.TextInput(label="Time (24-hour H:MM, server timezone)", placeholder="8:00", max_length=5)

    def __init__(self, view: "_SetupWizardView"):
        super().__init__()
        self._view = view

    async def on_submit(self, interaction: discord.Interaction):
        if not _valid_hhmm(self.time_in.value):
            await interaction.response.send_message("⚠️ Time must be `H:MM` (24-hour), e.g. `8:00`.", ephemeral=True)
            return
        self._view.pending_time = self.time_in.value.strip()
        await interaction.response.edit_message(content=self._view._content(), view=self._view)


@client.tree.command(name="setup", description="Guided step-by-step setup (channels, timezone, schedule)")
@app_commands.guild_only()
@admin_only()
async def setup_cmd(interaction: discord.Interaction):
    view = _SetupWizardView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(view._content(), view=view, ephemeral=True)


@client.tree.command(name="showconfig", description="Show this server's current settings")
@app_commands.guild_only()
@admin_only()
async def showconfig_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    text = await build_config(interaction.guild_id, client)
    await interaction.followup.send(f"```\n{text}\n```", ephemeral=True)


@client.tree.command(name="contributors", description="Submission leaderboard for a channel")
@app_commands.guild_only()
@admin_only()
async def contributors_cmd(interaction: discord.Interaction, category: Literal["quote", "icon"]):
    await interaction.response.defer(ephemeral=True)
    result = await build_contributors(interaction.guild_id, client, category)
    await interaction.followup.send(result, ephemeral=True)


async def _preview_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest 'rename' plus this guild's feature command slugs."""
    cur = (current or "").lower()
    opts = ["rename"] + [f["command"] for f in get_custom_features(interaction.guild_id) if f["command"]]
    return [app_commands.Choice(name=o, value=o) for o in opts if cur in o.lower()][:25]


@client.tree.command(name="preview", description="Dry-run the daily rename or a feature, posted here only")
@app_commands.describe(what="'rename', or a feature's command like 'meme'")
@app_commands.autocomplete(what=_preview_autocomplete)
@app_commands.guild_only()
@admin_only()
async def preview_cmd(interaction: discord.Interaction, what: str):
    target = what.strip().lower()
    if target == "rename":
        await interaction.response.defer(ephemeral=True)
        blocked = await process_rename(interaction.guild_id, client,
                                       override_post_channel=interaction.channel, preview=True)
        await interaction.followup.send(f"⚠️ {blocked}" if blocked else "✅ Rename preview posted above.",
                                        ephemeral=True)
        return
    feat = get_custom_feature_by_command(interaction.guild_id, target)
    if not feat:
        await interaction.response.send_message(
            f"⚠️ Nothing to preview for `{what}`. Use `rename` or a feature's command (see `/feature list`).",
            ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    ok, detail = await process_custom_daily(interaction.guild_id, client, feat,
                                            override_post_channel=interaction.channel, preview=True)
    await interaction.followup.send("✅ Preview posted above." if ok else f"⚠️ {detail}", ephemeral=True)


@client.tree.command(name="mystats", description="Your submission counts and last-picked dates")
@app_commands.guild_only()
async def mystats_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    result = await build_mystats(interaction.guild_id, client, interaction.user.id, interaction.user.display_name)
    await interaction.followup.send(result, ephemeral=True)


@client.tree.command(name="rename", description="Trigger a server rename now")
@app_commands.guild_only()
async def rename_cmd(interaction: discord.Interaction):
    gid = interaction.guild_id
    if get_active_bracket(gid):
        await interaction.response.send_message(
            "⚠️ A bracket is currently running, so renames are paused until it finishes. "
            "The winning name will become the server name.", ephemeral=True)
        return
    cfg = get_config(gid)
    if not cfg["enable_daily_quote"]:
        await interaction.response.send_message(
            "⚠️ Daily Quote feature is disabled for this server.", ephemeral=True)
        return
    if not cfg["rename_open"]:
        is_admin, _ = _perms(interaction)
        if not is_admin:
            await interaction.response.send_message(
                "⚠️ `/rename` is admins-only on this server.", ephemeral=True)
            return
    # Refuse up front rather than letting discord.py sleep through the guild
    # rename rate limit — that would leave this command hanging for minutes.
    wait = rename_cooldown_remaining(gid)
    if wait:
        await interaction.response.send_message(
            f"⏳ Discord limits server renames to 2 per 10 minutes. "
            f"Try again in ~{wait} minute{'s' if wait != 1 else ''}.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    blocked = await process_rename(gid, client, override_post_channel=interaction.channel)
    await interaction.followup.send(f"⚠️ {blocked}" if blocked else "✅ Rename posted.", ephemeral=True)


# (There is no built-in /song — "Song of the Day" is a normal feature with the
#  slug `song`, so /song is its auto-generated per-guild command.)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not TOKEN:
        log.critical("DISCORD_TOKEN environment variable not set — exiting.")
    else:
        client.run(TOKEN)
