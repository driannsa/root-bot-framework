from rootbot.core.bot import Bot

BANNED_WORDS = ["spamword", "badword"]

bot = Bot()


@bot.event
async def on_message(message):
    text = (message.content or "").lower()
    if any(word in text for word in BANNED_WORDS):
        await bot.say(
            message.container_id,
            f"Please watch your language in chat (message {message.id}).",
        )


@bot.command("delete", owner_only=True)
async def delete(ctx):
    target = ctx.arg_list[0] if ctx.arg_list else ""
    if not target:
        await ctx.reply("Usage: !delete <message id>")
        return
    await bot.api.delete_message(
        ctx.message.container_id, ctx.message.community_id, target
    )
    await ctx.reply(f"Deleted message {target}")


if __name__ == "__main__":
    bot.run()
