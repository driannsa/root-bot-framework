# modbot — a tiny moderation bot

Watches every message in every channel the account can see. When a
message contains a word from `BANNED_WORDS`, the bot posts a warning in
the same channel. It also adds one command:

- `!delete <message id>` — deletes a message by id. This command is
  **owner-only**: set `ROOTBOT_OWNER_ID` to your own Root user id and
  only that account can run it (with no owner configured, nobody can).

Run it:

```bash
ROOT_TOKEN=<the alt account token> ROOTBOT_OWNER_ID=<your user id> python3 -m examples.modbot.modbot
```

Edit `BANNED_WORDS` in `modbot.py` to taste.

> **Honesty note:** `!delete` is implemented from the mapped
> `root.v2.MessageGrpcService/Delete` request schema (container_id,
> community_id, id — carved from the official client's protobuf
> definitions, see `docs/reference/architecture.md`). Unlike the
> read/send/edit/pin paths, Delete has **not yet been verified live**
> against the real server; the first run is the test. The bot account
> also needs whatever moderation rights the community grants — a normal
> member may only be able to delete its own messages.
