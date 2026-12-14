# Local access

Horizon is a single-user personal server with no login. Anyone who can reach the server can use it, so it only accepts local connections:

- It binds to loopback (`127.0.0.1`) and rejects requests whose `Host` is not a loopback name, which blocks DNS-rebinding attacks from web pages.
- Write requests must come from a loopback `Origin`, so other websites cannot post to it.
- Responses deny framing (`X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`).
- The interactive API docs and `openapi.json` are disabled.

Do not bind it to a public interface or expose it through a reverse proxy. To use it from another device, tunnel over SSH, e.g. `ssh -L 8787:127.0.0.1:8787 you@laptop`.
