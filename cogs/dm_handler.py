import asyncio
import hashlib
import json
import logging
import os
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)

CONFIG_DIR = "user_configs"
os.makedirs(CONFIG_DIR, exist_ok=True)

# Optional secret salt in .env to prevent rainbow-table reversal of anonymous hashes
HASH_SALT = os.getenv("RAINFALL_HASH_SALT", "")
STAFF_NOTE_PREFIX = "//"


def hash_user_id(user_id: int) -> str:
    """Return a salted SHA-256 hash of the user ID for anonymity."""
    payload = f"{HASH_SALT}:{user_id}" if HASH_SALT else str(user_id)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class DMHandler(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # { guild_id: { filename_stem: config_dict } }
        self._config_cache: dict[int, dict[str, dict]] = {}
        # user_id -> {"messages": list[discord.Message], "prompt": discord.Message}
        self.awaiting_identity: dict[int, dict] = {}
        # user_hash -> discord.User
        self.anon_sessions: dict[str, discord.User] = {}
        self._recovered = False

    # ─── Cache & Disk Persistence ────────────────────────────────────────────

    def get_guild_dir(self, guild_id: int) -> str:
        path = os.path.join(CONFIG_DIR, str(guild_id))
        os.makedirs(path, exist_ok=True)
        return path

    def _ensure_guild_cached(self, guild_id: int) -> dict[str, dict]:
        if guild_id in self._config_cache:
            return self._config_cache[guild_id]

        self._config_cache[guild_id] = {}
        guild_dir = self.get_guild_dir(guild_id)
        for file in os.listdir(guild_dir):
            if not file.endswith(".json"):
                continue
            stem = file[:-5]
            path = os.path.join(guild_dir, file)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                data["_config_path"] = path
                self._config_cache[guild_id][stem] = data
            except Exception:
                log.exception("Failed to read ticket config %s", path)

        return self._config_cache[guild_id]

    def _stem_for_user(self, user_id: int, identity_mode: str) -> str:
        return hash_user_id(user_id) if identity_mode == "anonymous" else str(user_id)

    def load_user_config(self, guild_id: int, user: discord.abc.Snowflake) -> dict:
        cache = self._ensure_guild_cached(guild_id)

        stem_identified = str(user.id)
        if stem_identified in cache:
            config = cache[stem_identified]
            if config.get("identity_mode") == "identified":
                return config

        stem_anon = hash_user_id(user.id)
        if stem_anon in cache:
            config = cache[stem_anon]
            if config.get("identity_mode") == "anonymous":
                if isinstance(user, discord.User):
                    self.anon_sessions[stem_anon] = user
                return config

        return {}

    def save_user_config(self, guild_id: int, user: discord.User, data: dict) -> None:
        to_save = dict(data)
        to_save.pop("_config_path", None)

        identity_mode = to_save.get("identity_mode", "identified")
        stem = self._stem_for_user(user.id, identity_mode)
        path = os.path.join(self.get_guild_dir(guild_id), f"{stem}.json")

        to_save["guild_id"] = guild_id
        if identity_mode == "anonymous":
            user_hash = hash_user_id(user.id)
            to_save["user_hash"] = user_hash
            to_save["recovery_user_id"] = user.id
            self.anon_sessions[user_hash] = user

        with open(path, "w", encoding="utf-8") as f:
            json.dump(to_save, f, indent=4)

        to_save["_config_path"] = path
        self._ensure_guild_cached(guild_id)[stem] = to_save

    def delete_user_config(self, guild_id: int, user: discord.abc.Snowflake) -> None:
        config = self.load_user_config(guild_id, user)
        if not config:
            return
        path = config.get("_config_path")
        if path and os.path.exists(path):
            os.remove(path)

        identity_mode = config.get("identity_mode", "identified")
        stem = self._stem_for_user(user.id, identity_mode)
        self._ensure_guild_cached(guild_id).pop(stem, None)
        if identity_mode == "anonymous":
            self.anon_sessions.pop(stem, None)

    # ─── Startup Recovery ────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_ready(self):
        if self._recovered:
            return
        self._recovered = True
        await self.recover_anon_sessions()

    async def recover_anon_sessions(self):
        for guild in self.bot.guilds:
            cache = self._ensure_guild_cached(guild.id)
            for config in list(cache.values()):
                if not config.get("ticket_open", False) or config.get("identity_mode") != "anonymous":
                    continue
                user_hash = config.get("user_hash")
                recovery_id = config.get("recovery_user_id")
                if not user_hash or not recovery_id or user_hash in self.anon_sessions:
                    continue
                try:
                    user = self.bot.get_user(int(recovery_id)) or await self.bot.fetch_user(int(recovery_id))
                    self.anon_sessions[user_hash] = user
                    log.info("Recovered anon session for hash %s…", user_hash[:8])
                except Exception as e:
                    log.warning("Could not recover anon session %s…: %s", user_hash[:8], e)

    # ─── Thread Helpers ──────────────────────────────────────────────────────

    async def _get_or_fetch_thread(self, guild: discord.Guild, thread_id: int) -> Optional[discord.Thread]:
        thread = guild.get_thread(thread_id)
        if thread:
            return thread
        try:
            channel = await guild.fetch_channel(thread_id)
            if isinstance(channel, discord.Thread):
                return channel
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        return None

    async def _find_ticket_owner_and_config(
        self, thread: discord.Thread
    ) -> tuple[Optional[discord.User], dict]:
        cache = self._ensure_guild_cached(thread.guild.id)

        for stem, uconf in cache.items():
            if uconf.get("thread_id") != thread.id or not uconf.get("ticket_open", False):
                continue

            if uconf.get("identity_mode") == "anonymous":
                user_hash = uconf.get("user_hash")
                user = self.anon_sessions.get(user_hash) if user_hash else None
                if not user and uconf.get("recovery_user_id"):
                    try:
                        uid = int(uconf["recovery_user_id"])
                        user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                        if user_hash:
                            self.anon_sessions[user_hash] = user
                    except Exception:
                        pass
                return user, uconf
            else:
                try:
                    uid = int(stem)
                    user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                    return user, uconf
                except Exception:
                    return None, uconf

        return None, {}

    async def _forward_message(
        self,
        source: discord.Message,
        destination: discord.abc.Messageable,
        author_label: str,
        *,
        allow_mentions: bool = False,
    ) -> bool:
        files = [await a.to_file() for a in source.attachments] if source.attachments else None
        content = f"**{author_label}:** {source.content}" if source.content else None

        if source.stickers:
            names = ", ".join(s.name for s in source.stickers)
            sticker_note = f"[Sticker(s): {names}]"
            content = f"{content}\n{sticker_note}" if content else sticker_note

        if not content and not files:
            return False

        mentions = discord.AllowedMentions.default() if allow_mentions else discord.AllowedMentions.none()
        await destination.send(content=content, files=files, allowed_mentions=mentions)
        return True

    async def _archive_thread(self, thread: discord.Thread, closing_message: str) -> None:
        if not thread.name.startswith("[Closed]"):
            try:
                await thread.edit(name=f"[Closed] {thread.name}")
            except discord.HTTPException:
                log.warning("Could not rename thread %s", thread.id)

        await thread.send(closing_message)
        await asyncio.sleep(0.5)
        await thread.edit(archived=True)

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
            channel = guild.get_channel(int(thread_channel_id))
        except (ValueError, TypeError):
            return None

        if not isinstance(channel, discord.TextChannel):
            return None

        if identity_mode == "anonymous":
            thread_name = f"Anonymous Ticket ({hash_user_id(user.id)[:6]})"
        else:
            member = guild.get_member(user.id)
            display_name = member.display_name if member else user.name
            thread_name = f"{display_name}'s Ticket"

        try:
            thread = await channel.create_thread(
                name=thread_name[:100], type=discord.ChannelType.public_thread
            )
        except Exception:
            log.exception("Failed to create ticket thread in guild %s", guild.id)
            return None

        user_config = {
            "ticket_open": True,
            "identity_mode": identity_mode,
            "thread_id": thread.id,
            "guild_id": guild.id,
        }
        self.save_user_config(guild.id, user, user_config)
        return thread

    # ─── Close Ticket Commands ───────────────────────────────────────────────

    @app_commands.command(name="closeticket", description="Close your open ticket with the bot.")
    async def closeticket(self, interaction: discord.Interaction):
        if interaction.guild is not None:
            return await interaction.response.send_message(
                "This command can only be used in DMs.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        user = interaction.user
        closed_any = False

        for guild in self.bot.guilds:
            config = self.load_user_config(guild.id, user)
            if not config or not config.get("ticket_open", False):
                continue

            thread_id = config.get("thread_id")
            self.delete_user_config(guild.id, user)
            closed_any = True

            if thread_id:
                thread = await self._get_or_fetch_thread(guild, int(thread_id))
                if thread:
                    try:
                        await self._archive_thread(thread, "This ticket has been closed by the user.")
                    except discord.HTTPException:
                        log.warning("Failed to archive thread %s on user close", thread_id)

        if closed_any:
            await interaction.followup.send("Your ticket has been closed.", ephemeral=True)
        else:
            await interaction.followup.send("You don't have any open tickets.", ephemeral=True)

    @app_commands.command(
        name="staffcloseticket",
        description="[Staff] Close the ticket associated with this thread.",
    )
    @app_commands.default_permissions(manage_threads=True)
    @app_commands.checks.has_permissions(manage_threads=True)
    async def staffcloseticket(self, interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message(
                "This command must be used inside a ticket thread.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        channel = interaction.channel
        target_user, uconf = await self._find_ticket_owner_and_config(channel)

        if not uconf:
            return await interaction.followup.send(
                "No open ticket was found for this thread.", ephemeral=True
            )

        guild_id = interaction.guild.id

        if target_user:
            try:
                await target_user.send(
                    f"Your ticket in **{interaction.guild.name}** has been closed by a staff member."
                )
            except discord.HTTPException:
                pass
            self.delete_user_config(guild_id, target_user)
        else:
            identity_mode = uconf.get("identity_mode", "identified")
            stem = (
                uconf.get("user_hash")
                if identity_mode == "anonymous"
                else str(uconf.get("recovery_user_id", ""))
            )
            if stem:
                self._ensure_guild_cached(guild_id).pop(stem, None)
                self.anon_sessions.pop(stem, None)
                path = uconf.get("_config_path")
                if path and os.path.exists(path):
                    os.remove(path)

        try:
            await self._archive_thread(
                channel, f"This ticket has been closed by {interaction.user.display_name}."
            )
        except discord.Forbidden:
            return await interaction.followup.send(
                "Ticket data cleared, but I lack permissions to archive this thread.",
                ephemeral=True,
            )
        except discord.HTTPException:
            log.exception("Failed archiving thread %s", channel.id)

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

    # ─── Message Proxying ────────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return

        # ── User DMs ──────────────────────────────────────────────────────────
        if message.guild is None:
            user = message.author

            for guild in self.bot.guilds:
                config = self.load_user_config(guild.id, user)
                if not config or not config.get("ticket_open", False):
                    continue

                thread_id = config.get("thread_id")
                thread = await self._get_or_fetch_thread(guild, int(thread_id)) if thread_id else None
                if not thread:
                    continue

                if thread.archived:
                    try:
                        await thread.edit(archived=False)
                    except discord.HTTPException:
                        pass

                identity_prefix = (
                    f"Anonymous ({config.get('user_hash', '')[:6]})"
                    if config.get("identity_mode") == "anonymous"
                    else user.name
                )
                try:
                    sent = await self._forward_message(
                        message, thread, identity_prefix, allow_mentions=False
                    )
                    if sent:
                        await message.add_reaction("📩")
                except discord.HTTPException:
                    await user.send("⚠️ Failed to deliver that message (check attachment sizes).")
                return

            # No open ticket — check if an identity prompt is already pending
            if user.id in self.awaiting_identity:
                self.awaiting_identity[user.id]["messages"].append(message)
                try:
                    await message.add_reaction("⏳")
                except discord.HTTPException:
                    pass
                return

            pending_entry = {"messages": [message]}
            self.awaiting_identity[user.id] = pending_entry
            view = IdentityChoiceView(self, user)
            try:
                await user.send(
                    "Would you like to open this ticket **Anonymously** or be **Identified** to staff?",
                    view=view,
                )
            except discord.HTTPException:
                self.awaiting_identity.pop(user.id, None)

        # ── Staff Thread ──────────────────────────────────────────────────────
        elif isinstance(message.channel, discord.Thread):
            if message.content and message.content.startswith(STAFF_NOTE_PREFIX):
                return

            target_user, _ = await self._find_ticket_owner_and_config(message.channel)
            if not target_user:
                return

            try:
                sent = await self._forward_message(
                    message, target_user, message.author.display_name, allow_mentions=True
                )
                if sent:
                    await message.add_reaction("📩")
            except discord.Forbidden:
                await message.channel.send("⚠️ Could not deliver message: user has DMs disabled.")
            except discord.HTTPException:
                await message.channel.send("⚠️ Failed to deliver message (check attachment sizes).")


# ─── Interactive Views ───────────────────────────────────────────────────────


class IdentityChoiceView(discord.ui.View):
    def __init__(self, handler: DMHandler, user: discord.User):
        super().__init__(timeout=120)
        self.handler = handler
        self.user = user
        self._completed = False

    def _lock_items(self) -> None:
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]

    async def on_timeout(self) -> None:
        if not self._completed:
            self.handler.awaiting_identity.pop(self.user.id, None)

    @discord.ui.button(label="Anonymous", style=discord.ButtonStyle.secondary)
    async def anonymous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.proceed(interaction, "anonymous")

    @discord.ui.button(label="Identified", style=discord.ButtonStyle.primary)
    async def identified(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.proceed(interaction, "identified")

    async def proceed(self, interaction: discord.Interaction, mode: str):
        if self._completed:
            return
        self._completed = True
        self._lock_items()
        await interaction.response.edit_message(
            content=f"You chose **{mode.title()}**. Setting up your ticket...", view=self
        )

        mutual_guilds = []
        config_manager = self.handler.bot.get_cog("ConfigManager")
        for guild in self.user.mutual_guilds:
            if config_manager and config_manager.load_config(guild).get("rainfall_thread_channel"):
                mutual_guilds.append(guild)

        if not mutual_guilds:
            self.handler.awaiting_identity.pop(self.user.id, None)
            await self.user.send("I couldn't find any servers where you can open a ticket.")
            return

        if len(mutual_guilds) == 1:
            await self.finalize_ticket(mode, mutual_guilds[0])
        else:
            view = GuildChoiceView(self.handler, self.user, mode, mutual_guilds[:25])
            await self.user.send("Which server would you like to submit this ticket in?", view=view)

    async def finalize_ticket(self, mode: str, guild: discord.Guild):
        pending = self.handler.awaiting_identity.pop(self.user.id, None)
        queued_messages: list[discord.Message] = pending["messages"] if pending else []

        thread = await self.handler.create_ticket_thread(self.user, guild, mode)
        if not thread:
            await self.user.send(f"Could not create a ticket in **{guild.name}**.")
            return

        await thread.send(
            f"📩 New **{mode.title()}** Ticket opened. "
            f"*(Messages starting with `{STAFF_NOTE_PREFIX}` stay internal and are not sent to the user.)*"
        )

        identity_prefix = (
            f"Anonymous ({hash_user_id(self.user.id)[:6]})"
            if mode == "anonymous"
            else self.user.name
        )
        for msg in queued_messages:
            try:
                sent = await self.handler._forward_message(
                    msg, thread, identity_prefix, allow_mentions=False
                )
                if sent:
                    await msg.add_reaction("📩")
            except discord.HTTPException:
                log.warning("Failed to forward queued message %s", msg.id)

        await self.user.send(
            f"Your {mode} ticket has been created in **{guild.name}**. "
            "Use `/closeticket` when you're finished. (Note: message edits are not forwarded.)"
        )


class GuildChoiceView(discord.ui.View):
    def __init__(
        self,
        handler: DMHandler,
        user: discord.User,
        mode: str,
        guilds: list[discord.Guild],
    ):
        super().__init__(timeout=120)
        self.handler = handler
        self.user = user
        self.mode = mode
        self._completed = False

        options = [discord.SelectOption(label=g.name[:100], value=str(g.id)) for g in guilds]
        self.select = discord.ui.Select(placeholder="Choose a server", options=options)
        self.select.callback = self.select_guild
        self.add_item(self.select)

    async def on_timeout(self) -> None:
        if not self._completed:
            self.handler.awaiting_identity.pop(self.user.id, None)

    async def select_guild(self, interaction: discord.Interaction):
        if self._completed:
            return
        self._completed = True
        self.select.disabled = True

        guild_id = int(interaction.data["values"][0])  # type: ignore[index]
        guild = self.handler.bot.get_guild(guild_id)
        if not guild:
            self.handler.awaiting_identity.pop(self.user.id, None)
            await interaction.response.edit_message(content="Could not find that server.", view=self)
            return

        await interaction.response.edit_message(
            content=f"Creating your ticket in **{guild.name}**...", view=self
        )
        await IdentityChoiceView(self.handler, self.user).finalize_ticket(self.mode, guild)


async def setup(bot: commands.Bot):
    await bot.add_cog(DMHandler(bot))