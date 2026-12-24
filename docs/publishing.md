# Artifacts and publishing them

The `artifacts` extension (`airanis_harness.builtin.artifacts`) keeps what the assistant makes: an interactive page,
a small app or game, an SVG picture, a Mermaid diagram, a Markdown document. Each one is kept with its versions in
the store (entity `artifact`) and opened in the apps (menu › Activity › Artifacts). The person can change one with
the assistant: the app opens a chat that knows the artifact, and every change is a new version.

A page made in a conversation is that conversation's app: the Android app opens it from a button at the top right of
the chat, which offers to make one when there is none. `artifacts.checklist` makes the common case, a list to tick with
an explanation shown once an item is ticked. A page keeps what the person does in it with `window.airanis` (`state`,
`save(object)`), stored apart from its versions (entity `artifact_state`); a published page does not have it.

Artifacts stay private: their owner sees them, in the apps, and the people of a shared conversation the page it shows. **Publishing is optional and off by default.**

## Publishing

With publishing on, the person publishes an artifact from the app (Options › Publish as a web page). The model never
publishes on its own. The harness writes a frozen copy of the version chosen as a plain HTML file; your web server
serves it, behind your own sign-in.

```toml
[extensions]
enabled = ["airanis_harness.builtin.artifacts"]   # with the others

[extensions.artifacts]
publish_dir = "/app/pages"                 # a folder the harness writes and the web server reads
publish_url = "https://pages.example.org"  # where the web server serves <publish_dir>/site
publish_index = false                      # true: site/index.html lists every page
```

- `<publish_dir>/site/<address>/index.html`: the page. Serve **only** `site/`.
- `<publish_dir>/meta/<address>.json`: whose page it is (never served).
- The address is the title followed by a random part (`menu-de-noel-k3v9q2mxa7ce`): it cannot be guessed. Someone
  allowed on the site only sees the pages whose link they were given, unless `publish_index = true`.
- Publishing again replaces the copy at the same address; removing the page (or deleting the artifact in the app)
  deletes it.

Routes (signed-in person, through the gateway):

    GET    /artifacts/publishing            {"enabled": bool, "url": str}
    POST   /artifacts/{id}/publish          {"version"?: int}  -> {"slug", "url", "version", "at"}
    DELETE /artifacts/{id}/publish

## Serving the pages safely

A page is code written by a model: serve it on **its own domain** (never the app's or the gateway's), behind your
sign-in, with a Content-Security-Policy that sandboxes it. With the `sandbox` directive the page has no origin: it
reads no cookie, calls no server and cannot reach the app, even on the same machine. Example with Caddy and an
identity provider that does forward authentication (Authelia here):

```caddy
pages.example.org {
    forward_auth localhost:9091 {
        uri /api/authz/forward-auth
    }
    root * /srv/pages                      # <publish_dir>/site, mounted read-only
    header {
        Content-Security-Policy "default-src 'none'; img-src 'self' data: blob: https:; media-src 'self' data:; style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com https://fonts.googleapis.com; font-src 'self' data: https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com https://fonts.gstatic.com; script-src 'unsafe-inline' 'unsafe-eval' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'; sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox"
        X-Content-Type-Options nosniff
        Referrer-Policy no-referrer
        Cache-Control "no-store"
    }
    file_server
}
```

The libraries a page may load are the same as in the app's preview (cdnjs, jsDelivr, unpkg).

## Guests: people who only see the pages

To show a page to someone who has no account on your assistant, give them a guest account that opens the pages'
domain and nothing else. With Authelia, a `guests` group, a password without second factor on the pages, and a
refusal everywhere else (rules are read in order, the first one that matches wins):

```yaml
access_control:
  default_policy: deny
  rules:
    - domain: pages.example.org
      policy: one_factor
      subject:
        - "group:admins"
        - "group:family"
        - "group:guests"
    - domain: ["example.org", "*.example.org"]
      policy: deny
      subject:
        - "group:guests"
    # … your other rules
```

The gateway refuses a guest too: give the group no profile in `[profiles]` of `gateway.toml`. A guest can open
every page whose link they have; for a page meant for one person only, remove it once it has been seen.
