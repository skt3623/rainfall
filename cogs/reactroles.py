import discord
from discord.ext import commands
from discord import app_commands
import os
import json
import asyncio

CONFIG_BASE = "guild_configs"

def get_config_path(guild_id: int):
    return os.path.join(CONFIG_BASE, str(guild_id), "config.json")

def load_config(guild_id: int):
    path = get_config_path(guild_id)
    if not os.path.exists(path):
        return {}
    with open(path, "r") as f:
        return json.load(f)

def save_config(guild_id: int, config: dict):
    path = get_config_path(guild_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(config, f, indent=4)

async def is_rainfall_staff(user: discord.Member, config: dict, bot: commands.Bot) -> bool:
    config_manager = bot.get_cog("ConfigManager")
    if config_manager and isinstance(user, discord.Member):
        return await config_manager.is_staff(user, user.guild)
    return (
        await bot.is_owner(user)
        or user.id in config.get("rainfall_staff", [])
        or user.id in config.get("rainfall_admins", [])
    )

def emoji_matches(payload_emoji: discord.PartialEmoji, stored: str) -> bool:
    """
    Compare a reaction payload emoji against a stored emoji string.
    Handles Unicode emojis (e.g. ✅) and custom emojis (e.g. <:name:id> or <a:name:id>).
    """
    # Direct string match (works for Unicode)
    if str(payload_emoji) == stored:
        return True
    # Custom emoji: stored may be <:name:id> or <a:name:id>
    if payload_emoji.id is not None:
        if stored == f"<:{payload_emoji.name}:{payload_emoji.id}>":
            return True
        if stored == f"<a:{payload_emoji.name}:{payload_emoji.id}>":
            return True
    return False

class ReactRoles(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="set_react_message", description="Set the message ID for reaction roles.")
    async def set_react_message(self, interaction: discord.Interaction, message_id: str):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("This command must be used in a server.", ephemeral=True)

        config = load_config(guild.id)
        if not await is_rainfall_staff(interaction.user, config, self.bot):
            return await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)

        config["reaction_message_id"] = message_id
        save_config(guild.id, config)
        await interaction.response.send_message(f"Reaction role message ID set to `{message_id}`.", ephemeral=True)

    @app_commands.command(name="set_react_role", description="Bind emojis to add or remove a role.")
    async def set_react_role(
        self,
        interaction: discord.Interaction,
        add_emoji: str,
        add_role: discord.Role,
        remove_emoji: str,
        remove_role: discord.Role
    ):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("This command must be used in a server.", ephemeral=True)

        config = load_config(guild.id)
        if not await is_rainfall_staff(interaction.user, config, self.bot):
            return await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)

        config.setdefault("reaction_roles", {})
        config["reaction_roles"]["add"] = {"emoji": add_emoji, "role_id": add_role.id}
        config["reaction_roles"]["remove"] = {"emoji": remove_emoji, "role_id": remove_role.id}
        save_config(guild.id, config)

        await interaction.response.send_message(
            f"Set up reaction roles:\n"
            f"➕ `{add_emoji}` → adds {add_role.mention}\n"
            f"➖ `{remove_emoji}` → removes {remove_role.mention}",
            ephemeral=True
        )

    @app_commands.command(name="init_react_message", description="Add the configured reactions to the reaction role message.")
    async def init_react_message(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("This command must be used in a server.", ephemeral=True)

        config = load_config(guild.id)
        if not await is_rainfall_staff(interaction.user, config, self.bot):
            return await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)

        message_id = config.get("reaction_message_id")
        rr_config = config.get("reaction_roles", {})
        if not message_id or not rr_config:
            return await interaction.response.send_message("Reaction message or roles not configured yet.", ephemeral=True)

        channel = interaction.channel
        try:
            message = await channel.fetch_message(int(message_id))
            if add_conf := rr_config.get("add"):
                await message.add_reaction(add_conf["emoji"])
            if remove_conf := rr_config.get("remove"):
                await message.add_reaction(remove_conf["emoji"])
            await interaction.response.send_message("✅ Reactions added to message.", ephemeral=True)
        except discord.NotFound:
            await interaction.response.send_message("Message not found in this channel.", ephemeral=True)

    @app_commands.command(name="proxy", description="Make the bot send a message on your behalf.")
    async def proxy(self, interaction: discord.Interaction, message: str):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("This command must be used in a server.", ephemeral=True)

        config = load_config(guild.id)
        if not await is_rainfall_staff(interaction.user, config, self.bot):
            return await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)

        await interaction.channel.send(message)
        await interaction.response.send_message("✅ Message sent.", ephemeral=True)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return  # ignore DMs

        config = load_config(payload.guild_id)
        message_id = str(config.get("reaction_message_id"))
        if not message_id or str(payload.message_id) != message_id:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = guild.get_member(payload.user_id)
        if not member or member.bot:
            return

        rr_config = config.get("reaction_roles", {})
        add_conf = rr_config.get("add")
        remove_conf = rr_config.get("remove")

        # Debug: print what emoji was received vs what's stored
        print(f"[ReactRoles] Reaction received: str={str(payload.emoji)!r}, id={payload.emoji.id}, name={payload.emoji.name!r}")
        if add_conf:
            print(f"[ReactRoles] Stored add emoji: {add_conf['emoji']!r}")
        if remove_conf:
            print(f"[ReactRoles] Stored remove emoji: {remove_conf['emoji']!r}")

        try:
            if add_conf and emoji_matches(payload.emoji, add_conf["emoji"]):
                role = guild.get_role(add_conf["role_id"])
                if role:
                    await member.add_roles(role, reason="Reaction role add")
                    print(f"[ReactRoles] Added role {role.name} to {member}")
            elif remove_conf and emoji_matches(payload.emoji, remove_conf["emoji"]):
                role = guild.get_role(remove_conf["role_id"])
                if role:
                    await member.remove_roles(role, reason="Reaction role remove")
                    print(f"[ReactRoles] Removed role {role.name} from {member}")
        except discord.Forbidden:
            print(f"[ReactRoles] Forbidden: missing permissions to assign roles.")

        # Remove the reaction afterward
        channel = guild.get_channel(payload.channel_id)
        if channel:
            try:
                message = await channel.fetch_message(payload.message_id)
                await message.remove_reaction(payload.emoji, member)
            except discord.NotFound:
                pass
            except discord.Forbidden:
                pass


async def setup(bot: commands.Bot):
    await bot.add_cog(ReactRoles(bot))