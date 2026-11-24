import io
import json
import logging
import os
from typing import Union

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)

CONFIG_DIR = "guild_configs"
os.makedirs(CONFIG_DIR, exist_ok=True)

GuildLike = Union[discord.Guild, int]


def _resolve_guild_id(guild: GuildLike) -> int:
    return guild.id if isinstance(guild, discord.Guild) else int(guild)


class ConfigManager(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._cache: dict[int, dict] = {}

    # ─── Config Storage & Cache ──────────────────────────────────────────────

    def get_guild_config_path(self, guild: GuildLike) -> str:
        guild_id = _resolve_guild_id(guild)
        guild_folder = os.path.join(CONFIG_DIR, str(guild_id))
        os.makedirs(guild_folder, exist_ok=True)
        return os.path.join(guild_folder, "config.json")

    def load_config(self, guild: GuildLike) -> dict:
        guild_id = _resolve_guild_id(guild)
        if guild_id not in self._cache:
            path = self.get_guild_config_path(guild_id)
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        self._cache[guild_id] = json.load(f)
                except Exception:
                    log.exception("Failed to load config for guild %s", guild_id)
                    self._cache[guild_id] = {}
            else:
                self._cache[guild_id] = {}
        return self._cache[guild_id]

    def save_config(self, guild: GuildLike, data: dict) -> None:
        guild_id = _resolve_guild_id(guild)
        self._cache[guild_id] = data
        path = self.get_guild_config_path(guild_id)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)

    def update_config(self, guild: GuildLike, **updates) -> dict:
        """Merge top-level keys into a guild's config and persist atomically."""
        config = self.load_config(guild)
        config.update(updates)
        self.save_config(guild, config)
        return config

    # ─── Permission Helpers ──────────────────────────────────────────────────

    async def has_elevated_perms(self, user: discord.abc.User, guild: discord.Guild) -> bool:
        """True if user is bot owner, guild owner, or has server Administrator."""
        if await self.bot.is_owner(user):
            return True
        if isinstance(user, discord.Member):
            if user.guild_permissions.administrator or guild.owner_id == user.id:
                return True
        return False

    async def is_admin(self, user: discord.abc.User, guild: discord.Guild) -> bool:
        config = self.load_config(guild)
        if user.id in config.get("rainfall_admins", []):
            return True
        return await self.has_elevated_perms(user, guild)

    async def is_staff(self, user: discord.abc.User, guild: discord.Guild) -> bool:
        config = self.load_config(guild)
        if user.id in config.get("rainfall_staff", []) or user.id in config.get("rainfall_admins", []):
            return True
        return await self.has_elevated_perms(user, guild)

    # ─── App Command Checks & Error Handling ─────────────────────────────────

    @staticmethod
    def _require_level(level: str):
        async def predicate(interaction: discord.Interaction) -> bool:
            if not interaction.guild:
                raise app_commands.NoPrivateMessage()

            cog: ConfigManager = interaction.client.get_cog("ConfigManager")  # type: ignore
            if level == "elevated":
                allowed = await cog.has_elevated_perms(interaction.user, interaction.guild)
                msg = "Only the server owner, server administrators, or the bot owner can run this."
            elif level == "admin":
                allowed = await cog.is_admin(interaction.user, interaction.guild)
                msg = "Only Rainfall Admins, server administrators, or the bot owner can run this."
            else:
                allowed = await cog.is_staff(interaction.user, interaction.guild)
                msg = "Only Rainfall Staff, Admins, server administrators, or the bot owner can run this."

            if not allowed:
                raise app_commands.CheckFailure(msg)
            return True

        return app_commands.check(predicate)

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.NoPrivateMessage):
            msg = "This command can only be used inside a server."
        elif isinstance(error, app_commands.CheckFailure):
            msg = str(error) or "You don't have permission to run this command."
        else:
            log.exception("Unhandled error in ConfigManager command", exc_info=error)
            msg = "An unexpected error occurred while running this command."

        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    # ─── Configuration Slash Commands ────────────────────────────────────────

    @app_commands.command(name="set_thread_channel", description="Set the Rainfall thread channel for this guild.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @_require_level("admin")
    async def set_thread_channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        perms = channel.permissions_for(interaction.guild.me)
        required = {
            "View Channel": perms.view_channel,
            "Send Messages": perms.send_messages,
            "Create Public Threads": perms.create_public_threads,
            "Send Messages in Threads": perms.send_messages_in_threads,
        }
        missing = [name for name, granted in required.items() if not granted]
        if missing:
            return await interaction.response.send_message(
                f"I am missing required permissions in {channel.mention}: **{', '.join(missing)}**.",
                ephemeral=True,
            )

        self.update_config(interaction.guild, rainfall_thread_channel=channel.id)
        await interaction.response.send_message(
            f"Rainfall thread channel set to {channel.mention} (`{channel.id}`).",
            ephemeral=True,
        )

    @app_commands.command(name="add_admin", description="Add a user to the Rainfall Admins list.")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @_require_level("elevated")
    async def add_admin(self, interaction: discord.Interaction, member: discord.Member):
        config = self.load_config(interaction.guild)
        admin_list = config.setdefault("rainfall_admins", [])
        if member.id in admin_list:
            return await interaction.response.send_message(
                f"{member.display_name} is already in Rainfall Admins.", ephemeral=True
            )

        admin_list.append(member.id)
        self.save_config(interaction.guild, config)
        await interaction.response.send_message(
            f"Added {member.display_name} to Rainfall Admins.", ephemeral=True
        )

    @app_commands.command(name="remove_admin", description="Remove a user from the Rainfall Admins list.")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @_require_level("elevated")
    async def remove_admin(self, interaction: discord.Interaction, user: discord.User):
        config = self.load_config(interaction.guild)
        admin_list = config.get("rainfall_admins", [])
        if user.id not in admin_list:
            return await interaction.response.send_message(
                f"{user.display_name} is not in Rainfall Admins.", ephemeral=True
            )

        admin_list.remove(user.id)
        config["rainfall_admins"] = admin_list
        self.save_config(interaction.guild, config)
        await interaction.response.send_message(
            f"Removed {user.display_name} from Rainfall Admins.", ephemeral=True
        )

    @app_commands.command(name="add_staff", description="Add a staff member to the Rainfall Staff list.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @_require_level("admin")
    async def add_staff(self, interaction: discord.Interaction, member: discord.Member):
        config = self.load_config(interaction.guild)
        staff_list = config.setdefault("rainfall_staff", [])
        if member.id in staff_list:
            return await interaction.response.send_message(
                f"{member.display_name} is already in Rainfall Staff.", ephemeral=True
            )

        staff_list.append(member.id)
        self.save_config(interaction.guild, config)
        await interaction.response.send_message(
            f"Added {member.display_name} to Rainfall Staff.", ephemeral=True
        )

    @app_commands.command(name="remove_staff", description="Remove a staff member from the Rainfall Staff list.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @_require_level("admin")
    async def remove_staff(self, interaction: discord.Interaction, user: discord.User):
        config = self.load_config(interaction.guild)
        staff_list = config.get("rainfall_staff", [])
        if user.id not in staff_list:
            return await interaction.response.send_message(
                f"{user.display_name} is not in Rainfall Staff.", ephemeral=True
            )

        staff_list.remove(user.id)
        config["rainfall_staff"] = staff_list
        self.save_config(interaction.guild, config)
        await interaction.response.send_message(
            f"Removed {user.display_name} from Rainfall Staff.", ephemeral=True
        )

    @app_commands.command(name="view_config", description="View this guild's Rainfall config.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @_require_level("staff")
    async def view_config(self, interaction: discord.Interaction):
        config = self.load_config(interaction.guild)
        if not config:
            return await interaction.response.send_message("No config set for this guild yet.", ephemeral=True)

        formatted = json.dumps(config, indent=4)
        if len(formatted) <= 1900:
            await interaction.response.send_message(f"```json\n{formatted}\n```", ephemeral=True)
        else:
            buf = io.BytesIO(formatted.encode("utf-8"))
            await interaction.response.send_message(
                "Config is too large to display inline; attached below:",
                file=discord.File(buf, filename=f"config_{interaction.guild.id}.json"),
                ephemeral=True,
            )

    @app_commands.command(name="list_staff", description="List all Rainfall Admins and Staff in this guild.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @_require_level("staff")
    async def list_staff(self, interaction: discord.Interaction):
        config = self.load_config(interaction.guild)
        admin_list = config.get("rainfall_admins", [])
        staff_list = config.get("rainfall_staff", [])

        def resolve_name(uid: int) -> str:
            member = interaction.guild.get_member(uid)
            if member:
                return f"- {member.display_name} (`{uid}`)"
            cached_user = self.bot.get_user(uid)
            if cached_user:
                return f"- {cached_user.name} (left server, `{uid}`)"
            return f"- Unknown User (`{uid}`)"

        admins_str = "\n".join(resolve_name(uid) for uid in admin_list) if admin_list else "None set"
        staff_str = "\n".join(resolve_name(uid) for uid in staff_list) if staff_list else "None set"

        msg = f"**Rainfall Admins**:\n{admins_str}\n\n**Rainfall Staff**:\n{staff_str}"
        await interaction.response.send_message(msg[:1990], ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(ConfigManager(bot))