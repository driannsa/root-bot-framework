# Capturing the Root Bearer token

The bot logs in with the alt account's session Bearer token, read from the
real client's own traffic. Any setup that lets you inspect the official
client's HTTPS requests works; the bot only needs the token itself. The
full explanation, including what is verified and what is not, lives in
`docs/guide/token-capture.md`. The short version:

Verified facts: the client has no certificate pinning, every API request
to api.rootapp.com carries an `Authorization: Bearer <token>` header, the
token works from any host, and the client's API traffic ignores the
Windows system proxy, so the client process itself must be forced through
the proxy.

One verified recipe (Windows 11, one machine): mitmproxy plus Proxifier.

1. Start mitmdump on 127.0.0.1:8080, logging requests to
   api.rootapp.com.
2. Install the mitmproxy CA into the user Trusted Root store
   (`certutil -user -addstore Root mitmproxy-ca-cert.cer`).
3. Make sure the Windows system proxy is OFF. The login window follows it
   and fails through the proxy with a misleading credential error.
4. In Proxifier: proxy server 127.0.0.1:8080 (HTTPS), a rule sending the
   Root client executable through it, and a top rule sending 127.0.0.1
   targets Direct. Default rule stays Direct.
5. Fully restart the Root client. No re-login is needed; the saved
   session sends the token on every request.
6. Use the client briefly, stop mitmdump, and copy the
   `Authorization: Bearer <token>` value from any api.rootapp.com POST.
   That is `ROOT_TOKEN` for `.env`. Treat it like a password.

If the token stops working (the bot log fills with poll errors), capture
a fresh one and replace `ROOT_TOKEN`. Token lifetime is unknown.
