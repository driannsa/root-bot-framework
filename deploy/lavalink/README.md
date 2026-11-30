# Lavalink sidecar

The bot never talks to YouTube directly (datacenter IPs get bot-checked and
cookie sessions get SABR-flagged). A local Lavalink 4.2.2 with the
youtube-source plugin does all fetching; the bot resolves tracks through its
REST API and streams audio from `GET /youtube/stream/<videoId>`.

## Pieces

- `Lavalink.jar`, release 4.2.2 from
  https://github.com/lavalink-devs/Lavalink/releases (deploy.sh downloads it
  if missing).
- `plugins/youtube-plugin-<commit>.jar`, the youtube-source plugin must be
  built from source at commit `e41dd95f8bd134b51e75080fb28cc805fecb431a`
  (the PS4-UA TV fix is merged there but in no release):
  clone https://github.com/lavalink-devs/youtube-source, checkout that
  commit, `./gradlew :plugin:jar`, copy the jar into `plugins/`.
- `application.yml`, copy from `application.yml.template`, set the server
  password (also save it to `PASSWORD.txt`, mode 600, in the same folder,
  and point `LAVALINK_PASSWORD_FILE` in the bot's `.env` at that file -
  there is no default path; the bot reads it from there when
  `LAVALINK_PASSWORD` is not set).
- `lavalink.service` (in ../systemd) runs it; `start-lavalink.sh` is the
  manual equivalent.

## One-time YouTube OAuth device-code step (manual)

The TV client needs an OAuth refresh token from a **burner** Google account
(never your main, Google may terminate accounts used this way):

1. Start Lavalink once with `oauth.enabled: true` and no refreshToken.
2. The log prints a device code and https://www.google.com/device.
3. Open that URL signed in as the burner account and approve the code.
4. The log prints "Token retrieved successfully" and the refresh token.
5. Paste it into `application.yml` as `oauth.refreshToken`, restart Lavalink.
6. Verify: the log shows "YouTube access token refreshed successfully".

## Cipher

Signature deciphering uses the public demo cipher server
(https://cipher.kikkia.dev) by default. For heavy use, self-host
yt-cipher (https://github.com/kikkia/yt-cipher) and point
`remoteCipher.url` at it.
