# Hosting your own FornixDB server

FornixDB is local by default, and most people never need a server. Upgrading
changes nothing about how a local-only store behaves: no server starts, no network traffic
begins, and no sync tables or triggers are added. Everything here is opt-in.

Host a server when you want **one memory across several machines**, or for an
AI that has **no local store of its own** (for example a web connector). You run
it yourself, on a machine you control. There is no FornixDB cloud.

## How the pieces fit

```
   laptop ──push──┐
                  ├──  your server (fornixdb serve)  ──MCP──  web connector
  desktop ──push──┘          one store + auth.db
```

- **Machines with Claude Code (or any local AI)** keep their own store and
  *push* what they learn to the server, which holds everyone's. Recall and writes stay local and fast, and a
  machine that is offline works as usual.
- **Clients with no store** (a web connector, a hand-configured MCP client)
  use the server's store directly over MCP.
- **The server** holds one store plus `auth.db`, which holds the owner login,
  clients and token hashes. It is kept apart from the memories.

## 1. Install on the server machine

```bash
pip install "fornixdb @ git+https://github.com/itdtllc/fornixdb"
```

Use the same Python version you use elsewhere. The core needs nothing beyond
the standard library. On Windows the interpreter is `python` or `py`.

## 2. Set the owner login

```bash
fornixdb --db /srv/fornixdb/fornix.db server init --public-url https://memory.example.com
```

- **The owner password.** You choose it (at least 12 characters) and type it
  twice. Non-interactive setups can pass it in `FORNIXDB_OWNER_PASSWORD`.
- **The authenticator secret.** `init` prints a `secret:` line and an
  `otpauth://` line, **shown once**. Add the secret to an authenticator app,
  using its "enter a setup key" option, not "scan QR code":
  - **Apple Passwords (macOS / iOS):** make an entry for your server's
    domain (user `owner`, your password), then open it and choose **Edit → Set
    Up Code**. Paste **only** the value after `secret: `, and click **Use
    Setup Key**.
  - **Google Authenticator, Authy, 1Password, Bitwarden:** "Enter a setup key"
    / "Add code manually". Paste only the secret. The type is time-based, 6
    digits, 30 seconds.

  Check it: the app's code should change every 30 seconds. Paste the secret
  alone, without the word `secret:` and without spaces, or the app shows codes
  the server will refuse.
- **Running `init` again resets the password and secret.** Every connected
  web client then has to sign in again. To allow another web client's
  redirect address, use `server redirects --add URL` instead, which keeps the
  login.

## 3. Run it

Run the server on loopback, behind your own TLS reverse proxy:

```bash
fornixdb --db /srv/fornixdb/fornix.db serve --trust-proxy        # 127.0.0.1:8765
```

A minimal nginx site:

```nginx
server {
    listen 443 ssl;
    server_name memory.example.com;
    ssl_certificate     /etc/letsencrypt/live/memory.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/memory.example.com/privkey.pem;
    client_max_body_size 2m;
    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

- **`--trust-proxy`** takes the client address from the last
  `X-Forwarded-For` entry, which is the one your proxy adds, and only on
  connections from loopback. Login holds then apply to the real address.
- **Web connectors need a publicly trusted certificate**, such as Let's
  Encrypt, because they call from the vendor's servers.
- **LAN only?** Serve https directly with `--host 0.0.0.0 --tls-cert cert.pem
  --tls-key key.pem`. Plain http on a network address is refused unless you
  pass `--insecure-lan`.
- **Keep it running** with your platform's service manager: systemd,
  launchd, or a Windows service wrapper such as NSSM. Use a dedicated account
  that can write the store's folder.

Check it from another machine:

```bash
curl https://memory.example.com/healthz                  # ok
curl -X POST https://memory.example.com/mcp -d '{}'      # 401: a token is required
```

## 4. Connect a machine (sync)

On the **server**, make a token for each machine:

```bash
fornixdb --db /srv/fornixdb/fornix.db server token create --name laptop --out laptop.token
```

`--out` writes the token to an owner-only file and prints nothing secret.
Without it, the token is printed on one line, once. Copy the file to the
machine over a channel you trust, and delete the server's copy.

On the **machine**:

```bash
fornixdb sync set --to https://memory.example.com --token-file ~/.fornixdb/tokens/laptop.token
fornixdb sync
```

- **The first sync** sends everything this store holds. Other machines'
  memories are not copied down, so this machine's recall stays about its own
  work.
- **Corrections come back.** When a memory this store holds is superseded on
  the server, by a web client or another machine, the next sync retires it here
  and brings the memory that replaced it.
- **`fornixdb recall --hosted "..."`** asks the server's store, which holds
  everyone's memories. `timeline`, `show` and `lineage` take `--hosted` too.
  `brief` and the MCP startup context end with one line saying so, so an AI
  knows where to look when the local store has no answer.
- **An inbox lets another client leave this machine a note.** Off by default:

  ```bash
  fornixdb sync set --inbox for-laptop --inbox-from "Web Assistant"
  ```

  The next sync also fetches memories on the server that carry the topic
  `for-laptop` and were written by that client, including ones left before the
  inbox was set. The writer is the name shown as `[by ...]` in recall; without
  `--inbox-from`, any client that can write to the server can leave a note.
  Both options repeat. To address several machines, give the note each one's
  topic. `--inbox` with no topic uses `for-` and the computer's name. A memory's
  other topics and its project play no part. Replacing a
  note under the same title updates it on every machine that got it.
  `--no-inbox` turns it off. The server must support inboxes too.

  A connected client finds the inboxes by itself: once a machine has synced,
  `startup_context` on the server lists each inbox topic, its machine and when
  that machine last synced. `remember` answers with where the note will go, and
  warns when no inbox has that topic or the inbox doesn't accept that client.
- **The other direction needs no setup.** What a machine stores already goes up.
  To let a client see what your sessions are doing, have each session keep one
  status note under a fixed name and an agreed topic:

  ```bash
  fornixdb store --name status-api-work --topic for-assistant \
    --gist "STATUS api-work: migrating the schema. Waiting on owner: nothing"
  ```

  Storing under the same name replaces the note and keeps its history.
- **To copy everything both ways instead,** run `fornixdb sync set --two-way`
  (and `--push-only` to go back). Every machine then holds every memory on the
  server. Switching to push-only keeps what was already copied. `fornixdb
  configure` offers the same choice. A store that was syncing before 1.13.0
  stays two-way until you change it.
- **After that** the Claude Code hooks sync in the background at session end,
  and at most every ten minutes while you work. They never wait on the
  network.
- **Supersedes, links, topics and vectors travel too**, and nothing is stored
  twice.
- **`fornixdb sync status`** shows the last sync and what's waiting to send,
  `fornixdb doctor` includes it, and `fornixdb sync off` stops syncing while
  keeping everything.

**One store per machine.** If a machine has two stores in use (for example the
hooks writing one and the MCP server another), merge them first. Run
`fornixdb --db A merge B --dry-run`, then the same command without
`--dry-run`, point everything at `A`, and sync `A`.

## 5. Connect a web connector

In the web app's connector settings (for claude.ai: **Settings → Connectors →
Add custom connector**):

- **URL:** `https://memory.example.com/mcp`. The bare
  `https://memory.example.com` works too.
- **Connect:** your server's sign-in page opens and asks for three things:
  - **Name this client.** Any name. It's stamped as `writer` on everything
    the client stores.
  - **Owner password.**
  - **Authenticator code.** The 6 digits your app shows now. Each code
    works once.
- **Start a new chat** afterwards. Tools added mid-chat usually appear only
  in the next one.

The connector stays signed in and renews its own access. You sign in again
only if you revoke it, or reset the login with `server init`. The claude.ai
callbacks are allowed by default. For another vendor, add its redirect URI
with `server redirects --add URL`.

## 6. A hand-configured MCP client

```bash
fornixdb --db /srv/fornixdb/fornix.db server token create --name my-agent --out my-agent.token
claude mcp add --transport http fornixdb https://memory.example.com/mcp \
  --header "Authorization: Bearer $(cat my-agent.token)"
```

Scopes are `memory.read`, `memory.write` (the default for both) and
`owner-admin`. `owner-admin` is needed only for `fornixdb push`, which moves
a whole store into the server, and for `dream`.

## Running it

| Command (on the server, with `--db`) | What it does |
|---|---|
| `server status` | public URL, lock state, clients, login holds |
| `server clients` | every client: name, kind, last seen, calls |
| `server revoke NAME-or-ID` | cut a client off now |
| `server lock` / `server unlock` | refuse every token / accept them again |
| `server logins` / `server logins --clear` | wrong-login holds and refusals / lift them |
| `server devices` / `server devices --revoke ID\|all` | browsers you've signed in from |
| `server trust --add ADDR` | an address the login holds never apply to (none by default) |
| `server redirects --add URL` | allow a web client's redirect URI, keeping the login |

**Login protection.** Five wrong logins from one address hold that address
for a minute, then 2, 4 … up to 60 minutes. A browser you've signed in from
before is never held, so a stranger's guessing can't lock you out. It still
needs the password and a fresh code.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| "wrong password or code" | The authenticator was set up with more than the secret (the word `secret:`, a space, the `otpauth` line). Redo it with the secret alone. Or the code was used already (wait for the next one), or the device clock is off. |
| "too many failed logins; try again later" | Your address is held: wait, or run `server logins --clear` on the server. |
| The connector signs in but keeps asking again | Look at the server's access log for its calls. A 404 means the URL points somewhere the server doesn't serve. A 401 means the token was revoked or the login reset. |
| 403 on the sign-in page | A proxy is rewriting `Origin` or `Host`, or `--public-url` doesn't match the address in the browser. |
| `sync` refuses: "the server's store has the same identity as this one" | The machine's store is a copy of the server's. Each machine needs its own store; merge copies with `fornixdb merge`. |

## Security notes

- **The server's store is every memory you sync.** Put it on an encrypted
  disk, and back it up like any personal data.
- **Credentials.** The owner password is hashed with scrypt. Tokens are
  stored only as hashes. `auth.db` lives beside the store, not in it.
- **What gets logged.** Every request: who, which path, the status and the
  time. Never arguments, results, passwords or codes.
- **What a remote client can't do.** Tools that touch the server's own files,
  camera, sensors or models are never offered over HTTP.
