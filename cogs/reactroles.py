import json
import logging
import os
import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)

CONFIG_BASE = "guild_configs"
CUSTOM_EMOJI_RE = re.compile(r"^<a?:[a-zA-Z0-9_]+:(\d+)>$")


def extract_custom_emoji_id(emoji_str: str) -> Optional[int]:
    match = CUSTOM_EMOJI_RE.match(emoji_str.strip())
    return int(match.group(1)) if match else None


def emoji_matches(payload_emoji: discord.PartialEmoji, stored: str) -> bool:
    stored = stored.strip()
    if payload_emoji.id is not None:
        stored_id = extract_custom_emoji_id(stored)
        return stored_id is not None and payload_emoji.id == stored_id
    return str(payload_emoji) == stored


def staff_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            raise app_commands.NoPrivateMessage()

        cog: Optional["ReactRoles"] = interaction.client.get_cog("ReactRoles")  # type: ignore
        config = cog.get_config(interaction.guild.id) if cog else {}

        config_manager = interaction.client.get_cog("ConfigManager")
        if config_manager:
            if await config_manager.is_staff(interaction.user, interaction.guild):
                return True

        is_authorized = (
            await interaction.client.is_owner(interaction.user)
            or interaction.user.id in config.get("rainfall_staff", [])
            or interaction.user.id in config.get("rainfall_admins", [])
        )
        if not is_authorized:
            raise app_commands.CheckFailure("You are not authorized to use this command.")
        return True

    return app_commands.check(predicate)


class ReactRoles(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._config_cache: dict[int, dict] = {}

    def _get_config_path(self, guild_id: int) -> str:
        return os.path.join(CONFIG_BASE, str(guild_id), "config.json")

    def get_config(self, guild_id: int) -> dict:
        if guild_id not in self._config_cache:
            path = self._get_config_path(guild_id)
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    self._config_cache[guild_id] = json.load(f)
            else:
                self._config_cache[guild_id] = {}
        return self._config_cache[guild_id]

    def save_config(self, guild_id: int, config: dict) -> None:
        self._config_cache[guild_id] = config
        path = self._get_config_path(guild_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4)

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        msg = "An unexpected error occurred."
        if isinstance(error, app_commands.NoPrivateMessage):
            msg = "This command must be used in a server."
        elif isinstance(error, app_commands.CheckFailure):
            msg = str(error) or "You are not authorized to use this command."

        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="set_react_message", description="Set the message ID for reaction roles.")
    @staff_only()
    async def set_react_message(self, interaction: discord.Interaction, message_id: str):
        clean_id = message_id.strip()
        if not clean_id.isdigit():
            return await interaction.response.send_message(
                "Invalid message ID. Provide a numeric Discord message ID.", ephemeral=True
            )

        config = self.get_config(interaction.guild.id)
        config["reaction_message_id"] = clean_id
        config["reaction_channel_id"] = interaction.channel_id
        self.save_config(interaction.guild.id, config)

        await interaction.response.send_message(
            f"Reaction role message ID set to `{clean_id}` in {interaction.channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(name="set_react_role", description="Bind emojis to add or remove a role.")
    @staff_only()
    async def set_react_role(
        self,
        interaction: discord.Interaction,
        add_emoji: str,
        add_role: discord.Role,
        remove_emoji: str,
        remove_role: discord.Role,
    ):
        bot_member = interaction.guild.me
        for role in (add_role, remove_role):
            if role.is_default() or role.managed or role >= bot_member.top_role:
                return await interaction.response.send_message(
                    f"I cannot manage {role.mention}. Ensure it is below my highest role and not a bot/integration role.",
                    ephemeral=True,
                )

        add_emoji = add_emoji.strip()
        remove_emoji = remove_emoji.strip()

        config = self.get_config(interaction.guild.id)
        config["reaction_roles"] = {
            "add": {"emoji": add_emoji, "role_id": add_role.id},
            "remove": {"emoji": remove_emoji, "role_id": remove_role.id},
        }
        self.save_config(interaction.guild.id, config)

        await interaction.response.send_message(
            f"Set up reaction roles:\n"
            f"➕ {add_emoji} → adds {add_role.mention}\n"
            f"➖ {remove_emoji} → removes {remove_role.mention}",
            ephemeral=True,
        )

    @app_commands.command(
        name="init_react_message", description="Add the configured reactions to the reaction role message."
    )
    @staff_only()
    async def init_react_message(self, interaction: discord.Interaction):
        config = self.get_config(interaction.guild.id)
        message_id = config.get("reaction_message_id")
        rr_config = config.get("reaction_roles", {})

        if not message_id or not rr_config:
            return await interaction.response.send_message(
                "Reaction message or roles not configured yet.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)

        channel_id = config.get("reaction_channel_id", interaction.channel_id)
        channel = interaction.guild.get_channel(channel_id) or interaction.channel

        try:
            message = await channel.fetch_message(int(message_id))
            if add_conf := rr_config.get("add"):
                await message.add_reaction(add_conf["emoji"])
            if remove_conf := rr_config.get("remove"):
                await message.add_reaction(remove_conf["emoji"])
            await interaction.followup.send("✅ Reactions added to message.", ephemeral=True)
        except discord.NotFound:
            await interaction.followup.send("Message not found.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("Missing permissions to read history or add reactions.", ephemeral=True)
        except discord.HTTPException as e:
            await interaction.followup.send(f"Failed to add reaction (check that the emojis are valid): {e}", ephemeral=True)

    @app_commands.command(name="proxy", description="Make the bot send a message on your behalf.")
    @staff_only()
    async def proxy(self, interaction: discord.Interaction, message: str):
        await interaction.channel.send(
            message,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
        )
        await interaction.response.send_message("✅ Message sent.", ephemeral=True)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return

        config = self.get_config(payload.guild_id)
        target_message_id = config.get("reaction_message_id")
        if not target_message_id or str(payload.message_id) != str(target_message_id):
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if not member or member.bot:
            return

        rr_config = config.get("reaction_roles", {})
        add_conf = rr_config.get("add")
        remove_conf = rr_config.get("remove")

        matched = False
        try:
            if add_conf and emoji_matches(payload.emoji, add_conf["emoji"]):
                matched = True
                role = guild.get_role(add_conf["role_id"])
                if role:
                    await member.add_roles(role, reason="Reaction role add")
                    log.info("Added role %s to %s (%s)", role.name, member, guild.id)
            elif remove_conf and emoji_matches(payload.emoji, remove_conf["emoji"]):
                matched = True
                role = guild.get_role(remove_conf["role_id"])
                if role:
                    await member.remove_roles(role, reason="Reaction role remove")
                    log.info("Removed role %s from %s (%s)", role.name, member, guild.id)
        except discord.Forbidden:
            log.warning("Missing permissions to assign/remove roles in guild %s", guild.id)

        if matched:
            channel = guild.get_channel(payload.channel_id)
            if isinstance(channel, discord.abc.Messageable):
                try:
                    partial_msg = channel.get_partial_message(payload.message_id)
                    await partial_msg.remove_reaction(payload.emoji, member)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass


async def setup(bot: commands.Bot):
    await bot.add_cog(ReactRoles(bot))