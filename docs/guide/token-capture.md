---
title: "Capture a Root Session Token — RootBot"
description: "How to capture a Root account session Bearer token with Proxifier and mitmproxy — the same token-login trick used for Discord bots — and use it as ROOT_TOKEN."
---

# Token Capture

The bot logs in with the alt account's session Bearer token, captured from
the real client's own traffic — the same trick as Discord token login.
Every API call the bot makes is a grpc-web POST to
`https://api.rootapp.com` carrying one header:

```
Authorization: Bearer <token>
```

There is no certificate pinning. The catch is routing: **the client's API
traffic ignores the Windows system proxy**, so a plain proxy setup only
catches the updater. Proxifier forces just the Root client through
mitmproxy instead.

## What you need

- A Windows PC with the Root client installed and **signed in as the alt
  account** (a saved session is enough — no re-login is needed during the
  capture).
- [mitmproxy](https://mitmproxy.org/) installed.
- [Proxifier](https://www.proxifier.com/) installed.

A working one-shot script (`root-mitm.ps1`) that starts/stops the mitmdump
side lives with the original research notes; the steps below are what it
automates.

## Steps

1. **Start mitmdump** on `127.0.0.1:8080` with an addon that logs requests
   to `api.rootapp.com` (headers + bodies) to a file.

2. **Install the mitmproxy CA into the *user* Trusted Root store:**

   ```powershell
   certutil -user -addstore Root mitmproxy-ca-cert.cer
   ```

   Remove it afterwards with:

   ```powershell
   certutil -user -delstore Root mitmproxy
   ```

3. **Turn the Windows system proxy OFF.** This is the step everyone gets
   wrong. Root's login leg (a browser/Turnstile window) *does* follow the
   system proxy and fails through MITM with a misleading
   "username or password wrong" error — on perfectly good credentials.
   The API traffic you actually want never used the system proxy anyway.

4. **Configure Proxifier:**
   - Add a proxy server: `127.0.0.1:8080`, type HTTPS.
   - Add a rule for the Root client executable
     (`Root.exe`, under `%LOCALAPPDATA%\Root\current\`) pointing at that
     proxy.
   - Add a **top** rule sending `127.0.0.1` targets **Direct** — without
     it, Proxifier loops the proxy's own connections back into itself
     (`502 Request destination unknown`).
   - Leave the Default rule on Direct, so nothing else on the PC is
     intercepted.

5. **Fully restart the Root client.** Its API connections are long-lived
   sockets opened at startup; arming the tap after the client is running
   captures nothing. No re-login is needed — the saved session sends the
   token on every request.

6. **Join a voice channel for ~20 seconds**, then stop mitmdump. A voice
   join guarantees a `SessionCreate` call goes by, but any API call
   carries the token.

7. **Extract the token.** In the capture, find any POST to
   `api.rootapp.com` and copy the `Authorization: Bearer <token>` value.
   That is `ROOT_TOKEN` for `.env`. Treat it like a password: it is a
   full session credential for the alt account.

## When the token dies

Token lifetime is unknown — the first captured token was still valid
after several hours of use, but it *will* eventually expire or be revoked
(logging out of the alt, changing its password, or "log out all devices"
kills it immediately). The symptom is unmistakable: the bot's log fills
with poll errors and every API call fails. The fix is simply to repeat
this capture and replace `ROOT_TOKEN`.

See also [Troubleshooting](/guide/troubleshooting).
