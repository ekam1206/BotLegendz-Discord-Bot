import discord
from discord import app_commands
from discord.ext import commands

class Basic(commands.Cog):
    def __init__(self, bot: commands.Bot | discord.Client):
        self.bot = bot

    @app_commands.command(name="ping", description="Check if the bot is alive.")
    async def ping(self, interaction: discord.Interaction):
        await interaction.response.send_message("Pong! 🏓", ephemeral=True)

    @app_commands.command(name="about", description="Info about this bot")
    async def about(self, interaction: discord.Interaction):
        embed = discord.Embed(title="Cloud Discord Bot", description="Bot + web admin panel.")
        embed.set_footer(text="Use /ping and the admin panel.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

async def setup(bot):
    await bot.add_cog(Basic(bot))  # type: ignore
