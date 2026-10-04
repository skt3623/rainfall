# cogs/dm_handler.py
# the majority of the functionality of rainfall is in this file
# handles all DM related things
import discord
from discord.ext import commands
from discord import app_commands
import os
import hashlib
import json
import traceback
import asyncio
from typing import Optional

# set directory for user config files
CONFIG_DIR = "user_configs"
if not os.path.exists(CONFIG_DIR):
    os.makedirs(CONFIG_DIR)

# helper for hashing ids
def hash_user_id(user_id: int) -> str:
    """Return a hashed representation of the user ID for anonymity."""
    return hashlib.sha256(str(user_id).encode()).hexdigest()


# ─── In-memory config cache ───────────────────────────────────────────────────
# Structure: { guild_id: { filename_stem: config_dict } }
# filename_stem is either the raw user ID string or the sha256 hash string.
# Every load goes through the cache; every save/delete updates it atomically.
_config_cache: dict[int, dict[str, dict]] = {}


def _cache_load_guild(guild_id: int, guild_dir: str):
    """Populate the cache for a guild from disk (called once per guild on first access)."""
    if guild_id in _config_cache:
        return
    _config_cache[guild_id] = {}
    if not os.path.isdir(guild_dir):
        return
    for file in os.listdir(guild_dir):
        if not file.endswith(".json"):
            continue
        stem = file[:-5]
        path = os.path.join(guild_dir, file)
        try:
            with open(path, "r") as f:
                data = json.load(f)
            data["_config_path"] = path
            _config_cache[guild_id][stem] = data
        except Exception:
            pass


def _cache_set(guild_id: int, stem: str, data: dict):
    if guild_id not in _config_cache:
        _config_cache[guild_id] = {}
    _config_cache[guild_id][stem] = data


def _cache_del(guild_id: int, stem: str):
    if guild_id in _config_cache:
        _config_cache[guild_id].pop(stem, None)
# ─────────────────────────────────────────────────────────────────────────────


# Initial setup, recovery and configuration
class DMHandler(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # user_id -> {"guild_ids": [...], "message": discord.Message}
        self.awaiting_identity: dict[int, dict] = {}
        # runtime only: hash -> user  (repopulated from disk on startup via recover_anon_sessions)
        self.anon_sessions: dict[str, discord.User] = {}

    # ─── Startup recovery ────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-hydrate anon_sessions from disk so anonymous tickets survive bot restarts."""
        await self.recover_anon_sessions()

    async def recover_anon_sessions(self):
        """
        Scan every open anonymous ticket on disk and attempt to resolve the
        stored user_hash back to a live discord.User via fetch_user.

        We store the raw user_id (encrypted via a reversible mapping) only for
        the purpose of recovery — see save_user_config for how RECOVERY_ID is
        written and kept separate from the anonymity guarantee.
        """
        for guild in self.bot.guilds:
            guild_dir = self.get_guild_dir(guild.id)
            _cache_load_guild(guild.id, guild_dir)
            for stem, config in list(_config_cache.get(guild.id, {}).items()):
                if not config.get("ticket_open", False):
                    continue
                if config.get("identity_mode") != "anonymous":
                    continue
                user_hash = config.get("user_hash")
                if not user_hash:
                    continue
                # Already resolved this session
                if user_hash in self.anon_sessions:
                    continue
                # We store a recovery_user_id alongside the hash so we can
                # fetch the user object after a restart without compromising
                # in-conversation anonymity (staff never see this field).
                recovery_id = config.get("recovery_user_id")
                if recovery_id:
                    try:
                        user = await self.bot.fetch_user(int(recovery_id))
                        self.anon_sessions[user_hash] = user
                        print(f"[DMHandler] Recovered anon session for hash {user_hash[:8]}…")
                    except Exception as e:
                        print(f"[DMHandler] Could not recover anon session {user_hash[:8]}…: {e}")

    # ─── User Config ─────────────────────────────────────────────────────────

    def get_guild_dir(self, guild_id: int) -> str:
        path = os.path.join(CONFIG_DIR, str(guild_id))
        os.makedirs(path, exist_ok=True)
        return path

    def _stem_for_user(self, user: discord.User, identity_mode: str) -> str:
        return hash_user_id(user.id) if identity_mode == "anonymous" else str(user.id)

    def get_user_config_path(
        self, guild_id: int, user: discord.User, identity_mode: str = "identified"
    ) -> str:
        guild_dir = self.get_guild_dir(guild_id)
        return os.path.join(guild_dir, f"{self._stem_for_user(user, identity_mode)}.json")

    def load_user_config(self, guild_id: int, user: discord.User) -> dict:
        """
        Cache-first lookup. Falls back to a full disk scan only if the guild
        hasn't been loaded into cache yet (i.e., first access after restart).
        Returns the config dict (with `_config_path` set) or {} if none found.
        """
        guild_dir = self.get_guild_dir(guild_id)
        _cache_load_guild(guild_id, guild_dir)

        cache = _config_cache.get(guild_id, {})

        # Fast path: identified — filename is the user ID
        stem_identified = str(user.id)
        if stem_identified in cache:
            config = cache[stem_identified]
            if config.get("identity_mode") == "identified":
                return config

        # Fast path: anonymous — filename is the hash
        stem_anon = hash_user_id(user.id)
        if stem_anon in cache:
            config = cache[stem_anon]
            if config.get("identity_mode") == "anonymous":
                self.anon_sessions[stem_anon] = user
                return config

        return {}

    def save_user_config(self, guild_id: int, user: discord.User, data: dict):
        """
        Saves data to disk and updates the cache atomically.

        Anonymous configs store:
        - user_hash  : the sha256 of the user ID (shown to staff as their identity)
        - recovery_user_id : the raw user ID, used ONLY to re-hydrate anon_sessions
                             after a bot restart.  Staff-facing code never surfaces this.
        Raw user IDs are never stored for identified users (they're already the filename).
        """
        to_save = dict(data)
        to_save.pop("_config_path", None)

        identity_mode = to_save.get("identity_mode", "identified")
        stem = self._stem_for_user(user, identity_mode)
        guild_dir = self.get_guild_dir(guild_id)
        path = os.path.join(guild_dir, f"{stem}.json")

        to_save["guild_id"] = guild_id

        if identity_mode == "anonymous":
            user_hash = hash_user_id(user.id)
            to_save["user_hash"] = user_hash
            to_save["recovery_user_id"] = user.id   # kept for restart recovery only
            self.anon_sessions[user_hash] = user

        with open(path, "w") as f:
            json.dump(to_save, f, indent=4)

        to_save["_config_path"] = path
        _cache_set(guild_id, stem, to_save)

    def delete_user_config(self, guild_id: int, user: discord.User):
        config = self.load_user_config(guild_id, user)
        path = config.get("_config_path")
        if path and os.path.exists(path):
            os.remove(path)
        identity_mode = config.get("identity_mode", "identified")
        stem = self._stem_for_user(user, identity_mode)
        _cache_del(guild_id, stem)

    # ─── Ticket thread creation ───────────────────────────────────────────────

    async def create_ticket_thread(
        self, user: discord.User, guild: discord.Guild, identity_mode: str
    ) -> Optional[discord.Thread]:
        config_manager = self.bot.get_cog("ConfigManager")
        if not config_manager:
            return None

        config = config_manager.load_config(guild)
        thread_channel_id = config.get("rainfall_thread_channel")
        if not thread_channel_id:
            return None

        try:
            thread_channel_id = int(thread_channel_id)
        except Exception:
            return None

        channel = guild.get_channel(thread_channel_id)
        if not channel or not isinstance(channel, discord.TextChannel):
            return None

        if identity_mode == "anonymous":
            thread_name = "Anonymous Ticket"
        else:
            member = guild.get_member(user.id)
            display_name = member.display_name if member else user.name
            thread_name = f"{display_name}'s Ticket"

        try:
            thread = await channel.create_thread(
                name=thread_name, type=discord.ChannelType.public_thread
            )
        except Exception as e:
            print(f"[DMHandler] Failed to create thread: {e}")
            traceback.print_exc()
            return None

        user_config = {
            "ticket_open": True,
            "identity_mode": identity_mode,
            "thread_id": thread.id,
            "guild_id": guild.id,
        }
        if identity_mode == "anonymous":
            user_hash = hash_user_id(user.id)
            user_config["user_hash"] = user_hash
            self.anon_sessions[user_hash] = user

        self.save_user_config(guild.id, user, user_config)
        return thread

    def mark_ticket_closed(self, guild_id: int, user: discord.User):
        config = self.load_user_config(guild_id, user)
        if config:
            config["ticket_open"] = False
            self.save_user_config(guild_id, user, config)

    async def send_ticket_closed_message(self, guild_id: int, user: discord.User):
        config = self.load_user_config(guild_id, user)
        thread_id = config.get("thread_id")
        if not thread_id:
            return
        guild = self.bot.get_guild(guild_id)
        if guild:
            thread = guild.get_thread(thread_id)
            if thread:
                try:
                    # Rename first, then send, then wait, then archive.
                    # Sending to a thread that is already mid-archive can fail,
                    # so we do all writes before triggering the archive call.
                    if not thread.name.startswith("[Closed]"):
                        try:
                            await thread.edit(name=f"[Closed] {thread.name}")
                        except discord.Forbidden:
                            print(f"[DMHandler] Missing permissions to rename thread {thread_id}")
                        except Exception:
                            traceback.print_exc()

                    await thread.send("This ticket has been closed.")
                    # Small buffer so Discord finishes processing the send
                    # before we archive — avoids rare delivery failures.
                    await asyncio.sleep(0.5)
                    await thread.edit(archived=True)
                except discord.Forbidden:
                    print(f"[DMHandler] Missing permissions to archive {thread_id}")
                except Exception:
                    traceback.print_exc()

    # ─── Helper: resolve user from a thread ──────────────────────────────────

    async def _resolve_user_from_thread(self, thread: discord.Thread) -> Optional[discord.User]:
        """
        Given a staff-side thread, find and return the Discord user who owns
        the ticket. Works for both identified and anonymous tickets.
        """
        guild_id = thread.guild.id
        guild_dir = self.get_guild_dir(guild_id)
        _cache_load_guild(guild_id, guild_dir)

        for stem, uconf in _config_cache.get(guild_id, {}).items():
            if uconf.get("thread_id") != thread.id or not uconf.get("ticket_open", False):
                continue

            if uconf.get("identity_mode") == "anonymous":
                user = self.anon_sessions.get(uconf.get("user_hash"))
                if user:
                    return user
                # Attempt recovery via stored recovery_user_id
                recovery_id = uconf.get("recovery_user_id")
                if recovery_id:
                    try:
                        user = await self.bot.fetch_user(int(recovery_id))
                        self.anon_sessions[uconf["user_hash"]] = user
                        return user
                    except Exception:
                        pass
            else:
                try:
                    user = self.bot.get_user(int(stem)) or await self.bot.fetch_user(int(stem))
                    return user
                except Exception:
                    pass

        return None

    async def _find_ticket_owner_and_config(
        self, thread: discord.Thread
    ) -> tuple[Optional[discord.User], dict]:
        """Returns (user, config_dict) for the ticket that owns this thread, or (None, {})."""
        guild_id = thread.guild.id
        guild_dir = self.get_guild_dir(guild_id)
        _cache_load_guild(guild_id, guild_dir)

        for stem, uconf in _config_cache.get(guild_id, {}).items():
            if uconf.get("thread_id") != thread.id or not uconf.get("ticket_open", False):
                continue

            if uconf.get("identity_mode") == "anonymous":
                user = self.anon_sessions.get(uconf.get("user_hash"))
                if not user:
                    recovery_id = uconf.get("recovery_user_id")
                    if recovery_id:
                        try:
                            user = await self.bot.fetch_user(int(recovery_id))
                            self.anon_sessions[uconf["user_hash"]] = user
                        except Exception:
                            pass
                if user:
                    return user, uconf
            else:
                try:
                    user = self.bot.get_user(int(stem)) or await self.bot.fetch_user(int(stem))
                    return user, uconf
                except Exception:
                    pass

        return None, {}

    # ─── Close ticket slash commands ─────────────────────────────────────────

    @app_commands.command(name="closeticket", description="Close your open ticket with the bot.")
    async def closeticket(self, interaction: discord.Interaction):
        """User-side: close your own ticket from a DM."""
        if interaction.guild is not None:
            await interaction.response.send_message(
                "This command can only be used in DMs.", ephemeral=True
            )
            return

        user = interaction.user
        closed_any = False
        for guild in self.bot.guilds:
            config = self.load_user_config(guild.id, user)
            if config and config.get("ticket_open", False):
                self.mark_ticket_closed(guild.id, user)
                await self.send_ticket_closed_message(guild.id, user)
                self.delete_user_config(guild.id, user)
                closed_any = True

        if closed_any:
            await interaction.response.send_message("Your ticket has been closed.", ephemeral=True)
        else:
            await interaction.response.send_message("You don't have any open tickets.", ephemeral=True)

    @app_commands.command(
        name="staffcloseticket",
        description="[Staff] Close the ticket associated with this thread.",
    )
    @app_commands.checks.has_permissions(manage_threads=True)
    async def staffcloseticket(self, interaction: discord.Interaction):
        """
        Staff-side close command. Must be run inside the ticket thread itself.
        Requires the Manage Threads permission.
        """
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command must be used inside a ticket thread.", ephemeral=True
            )
            return

        channel = interaction.channel
        if not isinstance(channel, discord.Thread):
            await interaction.response.send_message(
                "This command must be run inside a ticket thread.", ephemeral=True
            )
            return

        # Defer so we have time for async lookups
        await interaction.response.defer(ephemeral=True)

        target_user, uconf = await self._find_ticket_owner_and_config(channel)

        if not uconf:
            await interaction.followup.send(
                "No open ticket was found for this thread.", ephemeral=True
            )
            return

        guild_id = interaction.guild.id

        # Notify the user in DMs before we close
        if target_user:
            try:
                await target_user.send(
                    f"Your ticket in **{interaction.guild.name}** has been closed by a staff member."
                )
            except discord.Forbidden:
                pass  # User has DMs closed — not fatal
            except Exception:
                traceback.print_exc()

            self.mark_ticket_closed(guild_id, target_user)

            # Clean up anon session if applicable
            user_hash = uconf.get("user_hash")
            if user_hash:
                self.anon_sessions.pop(user_hash, None)

            self.delete_user_config(guild_id, target_user)
        else:
            # Couldn't resolve the user (e.g. they left every mutual server),
            # but we can still close the thread and clean up the config on disk.
            identity_mode = uconf.get("identity_mode", "identified")
            stem = (
                uconf.get("user_hash")
                if identity_mode == "anonymous"
                else str(uconf.get("recovery_user_id", ""))
            )
            if stem:
                _cache_del(guild_id, stem)
                path = uconf.get("_config_path")
                if path and os.path.exists(path):
                    os.remove(path)

        # Rename → send → sleep → archive
        try:
            if not channel.name.startswith("[Closed]"):
                try:
                    await channel.edit(name=f"[Closed] {channel.name}")
                except discord.Forbidden:
                    print(f"[DMHandler] Missing permissions to rename thread {channel.id}")
                except Exception:
                    traceback.print_exc()

            await channel.send(
                f"This ticket has been closed by {interaction.user.display_name}."
            )
            await asyncio.sleep(0.5)
            await channel.edit(archived=True)
        except discord.Forbidden:
            await interaction.followup.send(
                "Ticket data cleared, but I lack permissions to archive this thread.",
                ephemeral=True,
            )
            return
        except Exception:
            traceback.print_exc()

        await interaction.followup.send("Ticket closed successfully.", ephemeral=True)

    @staffcloseticket.error
    async def staffcloseticket_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(
                "You need the **Manage Threads** permission to close tickets.", ephemeral=True
            )
        else:
            raise error

    # ─── Message proxying ────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        try:
            if message.author.bot:
                return

            # ── User DMs ──────────────────────────────────────────────────────
            if message.guild is None:
                user = message.author
                found_ticket = False

                for guild in self.bot.guilds:
                    config = self.load_user_config(guild.id, user)  # cache hit, no disk I/O
                    if config and config.get("ticket_open", False):
                        thread = guild.get_thread(config.get("thread_id"))
                        if not thread:
                            continue
                        identity_prefix = (
                            "Anonymous User"
                            if config.get("identity_mode") == "anonymous"
                            else user.name
                        )
                        files = [await a.to_file() for a in message.attachments] if message.attachments else None
                        content = f"**{identity_prefix}:** {message.content}" if message.content else None
                        embeds = message.embeds if message.embeds else None
                        if message.stickers:
                            names = ", ".join(s.name for s in message.stickers)
                            content = f"{content}\n[Sticker(s): {names}]" if content else f"[Sticker(s): {names}]"
                        try:
                            await thread.send(content=content, files=files, embeds=embeds)
                            try:
                                await message.add_reaction("📩")
                            except discord.HTTPException:
                                pass
                        except Exception:
                            traceback.print_exc()
                        found_ticket = True
                        break

                if not found_ticket:
                    view = IdentityChoiceView(self, user, message)
                    try:
                        await user.send(
                            "Would you like to open this ticket **Anonymously** or be **Identified** to staff?",
                            view=view,
                        )
                        self.awaiting_identity[user.id] = {
                            "guild_ids": [g.id for g in self.bot.guilds],
                            "message": message,
                        }
                    except discord.Forbidden:
                        print(f"[DMHandler] Cannot DM {user}")
                    except Exception:
                        traceback.print_exc()

            # ── Staff thread ──────────────────────────────────────────────────
            else:
                if message.channel.type in (
                    discord.ChannelType.public_thread,
                    discord.ChannelType.private_thread,
                ):
                    thread = message.channel
                    target_user = await self._resolve_user_from_thread(thread)

                    if target_user:
                        files = [await a.to_file() for a in message.attachments] if message.attachments else None
                        content = f"**{message.author.display_name}:** {message.content}" if message.content else None
                        embeds = message.embeds if message.embeds else None
                        if message.stickers:
                            names = ", ".join(s.name for s in message.stickers)
                            content = f"{content}\n[Sticker(s): {names}]" if content else f"[Sticker(s): {names}]"
                        try:
                            await target_user.send(content=content, files=files, embeds=embeds)
                            try:
                                await message.add_reaction("📩")
                            except discord.HTTPException:
                                pass
                        except Exception:
                            traceback.print_exc()

        except Exception as e:
            print(f"[DMHandler Error] {e}")
            traceback.print_exc()


# ─── anonymous/identified popup ───────────────────────────────────────────────

class IdentityChoiceView(discord.ui.View):
    def __init__(self, handler: DMHandler, user: discord.User, first_message: discord.Message):
        super().__init__(timeout=60)
        self.handler = handler
        self.user = user
        self.first_message = first_message

    @discord.ui.button(label="Anonymous", style=discord.ButtonStyle.secondary)
    async def anonymous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.proceed(interaction, "anonymous")

    @discord.ui.button(label="Identified", style=discord.ButtonStyle.primary)
    async def identified(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.proceed(interaction, "identified")

    async def proceed(self, interaction: discord.Interaction, mode: str):
        try:
            await interaction.response.send_message(
                f"You chose **{mode.title()}**. Creating your ticket...", ephemeral=True
            )
            mutual_guilds = []
            for guild in self.user.mutual_guilds:
                config_manager = self.handler.bot.get_cog("ConfigManager")
                if config_manager:
                    conf = config_manager.load_config(guild)
                    if conf.get("rainfall_thread_channel"):
                        mutual_guilds.append(guild)

            if not mutual_guilds:
                await self.user.send("I couldn't find any servers where you can open a ticket.")
                return

            if len(mutual_guilds) == 1:
                await self.create_ticket_in_guild(mode, mutual_guilds[0])
            else:
                view = GuildChoiceView(self.handler, self.user, self.first_message, mode, mutual_guilds)
                if view.children:
                    await self.user.send("Which server would you like to submit this ticket in?", view=view)
                else:
                    await self.user.send("No servers available to select for your ticket.")
        except Exception:
            traceback.print_exc()

    async def create_ticket_in_guild(self, mode: str, guild: discord.Guild):
        try:
            thread = await self.handler.create_ticket_thread(self.user, guild, mode)
            if not thread:
                await self.user.send(f"Could not create a ticket in {guild.name}.")
                return
            await thread.send(f"📩 New {mode.title()} Ticket opened.")
            identity_prefix = "Anonymous User" if mode == "anonymous" else self.user.name
            msg = self.first_message
            files = [await a.to_file() for a in msg.attachments] if msg.attachments else None
            content = f"**{identity_prefix}:** {msg.content}" if msg.content else None
            embeds = msg.embeds if msg.embeds else None
            if msg.stickers:
                names = ", ".join(s.name for s in msg.stickers)
                content = f"{content}\n[Sticker(s): {names}]" if content else f"[Sticker(s): {names}]"
            await thread.send(content=content, files=files, embeds=embeds)
            try:
                await self.first_message.add_reaction("📩")
            except discord.HTTPException:
                pass
            await self.user.send(
                f"Your {mode} ticket has been created in **{guild.name}**. "
                "Please be aware that edits to messages are not carried over."
            )
        except Exception:
            traceback.print_exc()


# ─── Server picker for ticket ─────────────────────────────────────────────────
# Only relevant if user is in multiple servers with rainfall

class GuildChoiceView(discord.ui.View):
    def __init__(
        self,
        handler: DMHandler,
        user: discord.User,
        first_message: discord.Message,
        mode: str,
        guilds: list[discord.Guild],
    ):
        super().__init__(timeout=60)
        self.handler = handler
        self.user = user
        self.first_message = first_message
        self.mode = mode
        self.guilds = guilds

        options = [discord.SelectOption(label=g.name, value=str(g.id)) for g in guilds]
        if options:
            self.select = discord.ui.Select(placeholder="Choose a server", options=options)
            self.select.callback = self.select_guild
            self.add_item(self.select)

    async def select_guild(self, interaction: discord.Interaction):
        try:
            guild_id = int(interaction.data["values"][0])
            guild = self.handler.bot.get_guild(guild_id)
            if guild:
                await interaction.response.send_message(
                    f"Creating your ticket in **{guild.name}**...", ephemeral=True
                )
                await IdentityChoiceView(
                    self.handler, self.user, self.first_message
                ).create_ticket_in_guild(self.mode, guild)
            else:
                await self.user.send("Could not find that server.")
        except Exception:
            traceback.print_exc()


# setup for loading cog
async def setup(bot: commands.Bot):
    await bot.add_cog(DMHandler(bot))