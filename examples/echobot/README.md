# echobot — the smallest useful Root bot

A complete bot in one small file: `!ping` answers "pong", `!echo <text>`
repeats the text back, and startup prints what the bot is watching.

Run it:

```bash
ROOT_TOKEN=<the alt account token> python3 -m examples.echobot.echobot
```

The token can also live in a `.env` file (see `.env.example`). Capture it
once from the real client — see `docs/guide/token-capture.md`. The bot
discovers every community the account belongs to on its own; there is
nothing else to configure.
