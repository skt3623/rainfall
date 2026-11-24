import asyncio
import logging
import os
import sys
import traceback

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("RAINFALLTOKEN")
if not TOKEN:
    print("ERROR: RAINFALLTOKEN not found in environment. Set it in your .env or environment variables.")
    sys.exit(1)

discord.utils.setup_logging(level=logging.INFO)
log = logging.getLogger("rainfall")

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
COGS_DIR = os.path.join(SCRIPT_DIR, "cogs")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.dm_messages = True
intents.guild_messages = True

DESCRIPTION = (
    "I help users get in contact with staff members! Shoot me a DM to get started! "
    "If you do not feel comfortable identifying yourself to staffers, you may elect "
    "to anonymously send messages. Maintained by Sadie [@starbornewings] and Steph [@superpowers04]."
)


class RainfallBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="r;",
            description=DESCRIPTION,
            intents=intents,
            owner_ids={1505941446539350176},
        )
        self.failed_cogs: dict[str, str] = {}

    def discover_cogs(self) -> list[str]:
        if not os.path.exists(COGS_DIR):
            return []
        return [
            f"cogs.{filename[:-3]}"
            for filename in sorted(os.listdir(COGS_DIR))
            if filename.endswith(".py") and not filename.startswith("_")
        ]

    async def load_or_reload_cog(self, extension: str, *, reload: bool = False) -> tuple[bool, str]:
        try:
            if reload and extension in self.extensions:
                await self.reload_extension(extension)
            else:
                await self.load_extension(extension)
            self.failed_cogs.pop(extension, None)
            return True, ""
        except Exception as e:
            err = str(e)
            self.failed_cogs[extension] = err
            log.exception("Failed to load %s", extension)
            return False, err

    async def setup_hook(self) -> None:
        if not os.path.exists(COGS_DIR):
            log.critical("Cogs directory not found: %s", COGS_DIR)
            sys.exit(1)

        for ext in self.discover_cogs():
            ok, _ = await self.load_or_reload_cog(ext, reload=False)
            if ok:
                log.info("Loaded %s", ext)

        try:
            synced = await self.tree.sync()
            log.info("Synced %d global application commands.", len(synced))
        except Exception:
            log.exception("Failed to sync global application commands.")

    async def on_ready(self) -> None:
        log.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        await self.change_presence(
            activity=discord.Game(name="DM me to open a conversation with the staff team")
        )


bot = RainfallBot()


# ─── Global Error Handlers ───


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    cmd_name = interaction.command.name if interaction.command else "unknown"
    log.error("App command error in /%s:", cmd_name, exc_info=error)

    msg = "An error occurred while running this command."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    log.error("Prefix command error in %s:", ctx.command, exc_info=error)


@bot.event
async def on_error(event_method: str, *args, **kwargs):
    log.error("Unhandled error in event %s:\n%s", event_method, traceback.format_exc())


# ─── Owner Cog Management ───


async def cog_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    candidates = sorted(set(bot.discover_cogs()) | set(bot.extensions.keys()))
    return [
        app_commands.Choice(name=ext, value=ext)
        for ext in candidates
        if current.lower() in ext.lower()
    ][:25]


async def ensure_owner(interaction: discord.Interaction) -> bool:
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message("You don't look like Sadie...", ephemeral=True)
        return False
    return True


@bot.tree.command(name="reload_cog", description="Reload a bot Cog.")
@app_commands.default_permissions(administrator=True)
@app_commands.autocomplete(cog=cog_autocomplete)
async def reload_cog(interaction: discord.Interaction, cog: str):
    if not await ensure_owner(interaction):
        return
    ok, err = await bot.load_or_reload_cog(cog, reload=True)
    if ok:
        await interaction.response.send_message(f"Reloaded `{cog}` successfully!", ephemeral=True)
    else:
        await interaction.response.send_message(f"Failed to reload `{cog}`: `{err[:200]}`", ephemeral=True)


@bot.tree.command(name="load_cog", description="Load a bot Cog.")
@app_commands.default_permissions(administrator=True)
@app_commands.autocomplete(cog=cog_autocomplete)
async def load_cog(interaction: discord.Interaction, cog: str):
    if not await ensure_owner(interaction):
        return
    ok, err = await bot.load_or_reload_cog(cog, reload=False)
    if ok:
        await interaction.response.send_message(f"Loaded `{cog}` successfully!", ephemeral=True)
    else:
        await interaction.response.send_message(f"Failed to load `{cog}`: `{err[:200]}`", ephemeral=True)


@bot.tree.command(name="unload_cog", description="Unload a bot Cog.")
@app_commands.default_permissions(administrator=True)
@app_commands.autocomplete(cog=cog_autocomplete)
async def unload_cog(interaction: discord.Interaction, cog: str):
    if not await ensure_owner(interaction):
        return
    try:
        await bot.unload_extension(cog)
        bot.failed_cogs.pop(cog, None)
        await interaction.response.send_message(f"Unloaded `{cog}` successfully!", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"Failed to unload `{cog}`: `{str(e)[:200]}`", ephemeral=True)


@bot.tree.command(name="list_cogs", description="List all loaded and failed cogs.")
@app_commands.default_permissions(administrator=True)
async def list_cogs(interaction: discord.Interaction):
    if not await ensure_owner(interaction):
        return

    loaded = sorted(bot.extensions.keys())
    parts = [
        "**Loaded cogs:**\n" + "\n".join(f"- `{c}`" for c in loaded)
        if loaded
        else "No cogs are currently loaded."
    ]

    if bot.failed_cogs:
        failed_lines = "\n".join(f"- `{c}` → `{err[:120]}`" for c, err in bot.failed_cogs.items())
        parts.append(f"\n**Failed cogs:**\n{failed_lines}")

    await interaction.response.send_message("\n".join(parts)[:1990], ephemeral=True)


@bot.tree.command(name="load_all_cogs", description="Load all unloaded cogs from the cogs folder.")
@app_commands.default_permissions(administrator=True)
async def load_all_cogs(interaction: discord.Interaction):
    if not await ensure_owner(interaction):
        return

    if not os.path.exists(COGS_DIR):
        return await interaction.response.send_message(f"Cogs directory not found: `{COGS_DIR}`", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    loaded, failed = [], []

    for ext in bot.discover_cogs():
        if ext in bot.extensions:
            continue
        ok, err = await bot.load_or_reload_cog(ext, reload=False)
        (loaded if ok else failed).append(ext if ok else f"`{ext}`: `{err[:120]}`")

    parts = []
    if loaded:
        parts.append("**Loaded cogs:**\n" + "\n".join(f"- `{c}`" for c in loaded))
    if failed:
        parts.append("**Failed to load:**\n" + "\n".join(f"- {f}" for f in failed))
    msg = "\n\n".join(parts) if parts else "No new cogs to load."

    await interaction.followup.send(msg[:1990], ephemeral=True)


@bot.tree.command(name="reload_all_cogs", description="Reload all cogs in the cogs folder.")
@app_commands.default_permissions(administrator=True)
async def reload_all_cogs(interaction: discord.Interaction):
    if not await ensure_owner(interaction):
        return

    if not os.path.exists(COGS_DIR):
        return await interaction.response.send_message(f"Cogs directory not found: `{COGS_DIR}`", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    reloaded, failed = [], []

    for ext in bot.discover_cogs():
        ok, err = await bot.load_or_reload_cog(ext, reload=True)
        (reloaded if ok else failed).append(ext if ok else f"`{ext}`: `{err[:120]}`")

    parts = []
    if reloaded:
        parts.append("**Reloaded cogs:**\n" + "\n".join(f"- `{c}`" for c in reloaded))
    if failed:
        parts.append("**Failed to reload:**\n" + "\n".join(f"- {f}" for f in failed))
    msg = "\n\n".join(parts) if parts else "No cogs were reloaded."

    await interaction.followup.send(msg[:1990], ephemeral=True)


@bot.tree.command(name="sync_commands", description="Sync slash commands with Discord.")
@app_commands.default_permissions(administrator=True)
async def sync_commands(interaction: discord.Interaction):
    if not await ensure_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    synced = await bot.tree.sync()
    await interaction.followup.send(f"Synced {len(synced)} global commands.", ephemeral=True)


async def main():
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())