# Capturing the Root Bearer token

The bot logs in with the alt account's session Bearer token, captured from
the real client's own traffic (the same trick as Discord token login). The
client has no certificate pinning, but its API traffic ignores the Windows
system proxy, so a plain proxy setup only catches the updater — use
Proxifier to force just Root.exe through mitmproxy.

You need: a Windows PC with the Root client signed in as the **alt**
account, mitmproxy installed, and Proxifier installed. A working one-shot
script (`root-mitm.ps1`) that starts/stops the mitmdump side lives with the
original research notes; the steps below are what it automates.

1. Start mitmdump on 127.0.0.1:8080 with an addon that logs requests to
   api.rootapp.com (headers + bodies) to a file.
2. Install the mitmproxy CA into the **user** Trusted Root store
   (`certutil -user -addstore Root mitmproxy-ca-cert.cer`).
   Remove it afterwards with `certutil -user -delstore Root mitmproxy`.
3. Make sure the Windows **system proxy is OFF**. Root's login leg (a
   browser/Turnstile window) follows the system proxy and fails through
   MITM with a misleading "username or password wrong" error.
4. In Proxifier: add proxy server 127.0.0.1:8080 (HTTPS), add a rule for
   the Root client executable pointing at that proxy, and a top rule
   sending 127.0.0.1 targets Direct (avoids a proxy loop). Default rule
   stays Direct so nothing else is intercepted.
5. Fully restart the Root client (its API connections are long-lived and
   opened at startup; no re-login is needed — the saved session sends the
   token on every request).
6. Join a voice channel for ~20 seconds, then stop mitmdump.
7. In the capture, find any POST to api.rootapp.com and copy the
   `Authorization: Bearer <token>` value. That is `ROOT_TOKEN` for `.env`.
   Treat it like a password: it is a full session credential for the alt.

If the token stops working (the bot log fills with poll errors), repeat
this capture and replace `ROOT_TOKEN`. Token lifetime is unknown; the
first captured token was still valid after several hours of use.
