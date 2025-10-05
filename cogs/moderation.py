import discord
from discord import app_commands
from discord.ext import commands

def mod_only():
    def predicate(interaction: discord.Interaction) -> bool:
        perms = interaction.user.guild_permissions  # type: ignore
        return perms.manage_messages or perms.administrator
    return app_commands.check(predicate)

class Moderation(commands.Cog):
    def __init__(self, bot: commands.Bot | discord.Client):
        self.bot = bot

    @app_commands.command(name="purge", description="Delete the last N messages in this channel.")
    @app_commands.describe(count="How many messages to delete (1–200)")
    @mod_only()
    async def purge(self, interaction: discord.Interaction, count: int):
        if not 1 <= count <= 200:
            await interaction.response.send_message("Count must be 1–200.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        deleted = await interaction.channel.purge(limit=count)  # type: ignore
        await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(Moderation(bot))  # type: ignore
