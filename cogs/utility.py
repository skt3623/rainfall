import math

import discord
from discord import app_commands
from discord.ext import commands


class Utility(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="ping", description="Check the bot's latency.")
    async def ping(self, interaction: discord.Interaction):
        latency = self.bot.latency
        if not math.isfinite(latency):
            return await interaction.response.send_message(
                "Pong! Gateway latency is still initializing :( try again in a moment.",
                ephemeral=True,
            )

        latency_ms = round(latency * 1000)
        await interaction.response.send_message(f"Pong! `{latency_ms}ms`", ephemeral=True)

    @app_commands.command(name="getstarted", description="Instructions for using Rainfall.")
    async def getstarted(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="Getting Started with Rainfall",
            description=(
                "Rainfall lets you message the server staff team privately, either **Anonymously** "
                "or **Identified**. Anonymous mode could be useful for discussing sensitive informaion, reporting staff misconduct, or other concerns."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="1. Start a Ticket",
            value=(
                "Send Rainfall a **Direct Message (DM)** with what you'd like to say. "
                "You will be prompted to choose **Anonymous** or **Identified** before your message is sent."
            ),
            inline=False,
        )
        embed.add_field(
            name="2. Privacy & Anonymity",
            value=(
                "In **Anonymous** mode, server staff only see an anonymous session ID and cannot look up "
                "who you are. Temporary session data is deleted automatically once your ticket is closed. "
                "You can still choose to share your name in chat later if you wish."
            ),
            inline=False,
        )
        embed.add_field(
            name="3. Closing & Troubleshooting",
            value=(
                "• Run `/closeticket` in your DM with Rainfall at any time to close your ticket.\n"
                "• If Discord blocks your DM, enable **Direct Messages** under this server's **Privacy Settings**."
            ),
            inline=False,
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Utility(bot))