from rootbot.core.bot import Bot

bot = Bot()


@bot.event
async def on_ready(bot):
    print(
        f"echobot ready as {bot.self_id}, watching "
        f"{len(bot.watcher.containers)} channels",
        flush=True,
    )


@bot.command("ping")
async def ping(ctx):
    await ctx.reply("pong")


@bot.command("echo")
async def echo(ctx):
    await ctx.reply(ctx.args or "say what?")


if __name__ == "__main__":
    bot.run()
