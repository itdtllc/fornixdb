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
pip install "git+https://github.com/itdtllc/fornixdb@v1.32.0"
```

Use the same Python version you use elsewhere. The core needs nothing beyond
the standard library. On Windows the interpreter is `python` or `py`.

**Upgrading the server.** With the server's own Python, run
`python -m fornixdb --db /srv/fornixdb/fornix.db upgrade`, then restart the
service right away; it runs the old version until then. The command backs up the
store and `auth.db` first. Upgrade the server before your machines: a newer
machine works with an older server, but without the features that need both.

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
  web client then has to sign in again, and known browsers are forgotten.
  Computers' and assistants' own tokens keep working; `server revoke NAME`
  ends one. To allow another web client's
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
- **Give the server your time zone** if its clock is set to another, as on most
  rented servers (UTC): `serve --timezone America/Chicago`, or the environment
  variable `FORNIXDB_TIMEZONE`. Memories and reminders are stored with plain
  local times, so "tomorrow at 9" said through a connector means 9 on the
  server's clock. `sync` warns when the server and the computer differ. On
  Windows, zone names need `pip install tzdata`. Times already stored stay as
  they are.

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
- **Corrections come back.** When one of your assistants supersedes a memory this
  store holds, the next sync retires it here and brings the memory that replaced
  it. When another machine does, this store keeps its version, marked as having a
  newer one on the server. A memory forgotten in one place is
  forgotten in the others that hold it too (server and machine both need 1.17.0).
- **`fornixdb recall --hosted "..."`** asks the server's store, which holds
  everyone's memories. `timeline`, `show` and `lineage` take `--hosted` too.
  `brief` and the MCP startup context end with one line saying so, so an AI
  knows where to look when the local store has no answer.
- **Your assistants can leave this machine a note.** There is nothing to set up.
  The topic is `for-` and the name you gave this machine's token: `laptop` gets
  `for-laptop`. Ask a connected assistant to "leave a note for my laptop". It
  sees the list of machines in `startup_context`, saves the note with that
  topic, and `remember` answers with where the note will go. The note arrives at
  the machine's next sync, and updating it under the same title updates it there
  too. For several machines, use each one's topic.

  Only an assistant's notes are delivered: one connected through your sign-in
  page (section 5), or one with its own token (section 6). What another machine
  wrote never is, whatever its topics. `fornixdb sync status` shows
  this machine's topic, and `fornixdb sync set --no-inbox` turns the inbox off
  (`--inbox` turns it back on); `fornixdb configure` asks too. Server and
  machine both need 1.15.0.
  An inbox set by hand in 1.14.0 (`--inbox TOPIC`, `--inbox-from NAME`) keeps
  working as it was; `sync set --inbox` switches it to the automatic one.
- **A background timer fetches notes** (machines on 1.21.0 or later). A machine
  that syncs gets a timer from its operating system (a launchd agent on macOS, a
  hidden Task Scheduler task on Windows, a crontab line elsewhere) that runs a
  quiet sync every 10 minutes, so notes arrive even when no AI session is open.
  The first sync sets it up. `fornixdb sync timer off` removes it and keeps it
  off, `sync timer on` brings it back, and `fornixdb configure` asks too (1.21.1).
- **Shared tasks live on the server** (server and machines on 1.18.0 or later). A
  machine that syncs hands over the tasks it already had. From then on
  `fornixdb task list` and the `list_tasks` and `update_task` tools show every
  machine and connected assistant the same list. If the server can't be reached,
  a change waits on the machine and is sent later.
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
- **If you put a machine's store back from a backup**
  (`fornixdb backup --put-back FILE`), what it sent since that
  backup is still on the server: `fornixdb recall --hosted` finds it. To have it
  in the machine's own store again, run `fornixdb sync set --two-way`, `fornixdb
  sync`, and then `fornixdb sync set --push-only`. This copies the other
  machines' memories too. If the server goes back to a backup instead, each
  machine sends what is missing with its next sync; there is nothing to do.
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

**Any assistant you connect can leave notes for your machines.** That is the
default, and there is nothing to set up.

**Allow only certain assistants (optional).** Every app you connect from one
account can look the same to your server: your assistant, another chat, a coding
session. To tell one apart, introduce it, then switch the others off:

```bash
fornixdb --db /srv/fornixdb/fornix.db server introduce "My Assistant"
fornixdb --db /srv/fornixdb/fornix.db server senders --introduced-only
```

The first command prints a code that works once, for 10 minutes. Give it to the
assistant in its own chat, and it gets a pass that it sends with its notes. After
the second, notes without a pass are saved but not delivered to any machine. An
app without a pass also can't forget or replace a memory, mark one as replaced,
remove a topic, delete jotted notes, or change shared tasks and the registry. It
sees which reminders are due, but can't set one, use them up or confirm them, so
your computers still show yours and only yours.

- **The assistant has to keep the pass,** for example in its standing
  instructions. If its chats start over and it has nowhere to keep one, stay with
  the default. Anything that can read the pass and use the same connector can
  send notes under its name.
- **The pass stops working** after 30 days without use, or if you connect the
  app again. Introduce the assistant again then.
- **`server senders`** lists who you introduced. `--end NAME` stops one, and
  `--accept-any` goes back to the default.

**Report a coding session's saves (optional).** If Claude Code on a machine can
use the same connector, the hook described in
`fornixdb/adapters/claude_code_report.py` tells your server which saves are its
own, so they aren't taken for your assistant's. It sends a fingerprint, never
the text.

## 6. An AI with its own token

For an assistant that can't use a sign-in page: a local model, an agent you
wrote, a script, or any MCP client you configure by hand.

```bash
fornixdb --db /srv/fornixdb/fornix.db server token create --name my-agent --assistant --out my-agent.token
claude mcp add --transport http fornixdb https://memory.example.com/mcp \
  --header "Authorization: Bearer $(cat my-agent.token)"
```

`--assistant` says the token belongs to an AI and not to a machine. The notes it
saves with the MCP tools reach your machines' inboxes, as in section 4, and it
needs no introduction because the token says who it is. It can't be used to sync
a machine. `server revoke my-agent` cuts it off, and its undelivered notes stop too.
Without `--assistant`, the client can save and recall, but its notes stay on the
server.

Scopes are `memory.read`, `memory.write` (the default for both) and
`owner-admin`. `owner-admin` is needed only for `fornixdb push`, which moves
a whole store into the server, and for `dream`.

## Running it

| Command (on the server, with `--db`) | What it does |
|---|---|
| `server status` | public URL, lock state, clients, login holds |
| `server clients` | every client: name, kind, last seen, calls |
| `server revoke NAME-or-ID` | cut a client off now |
| `server introduce NAME` / `server senders` | let one assistant leave notes / see who may |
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
- **Who may do what.** A login that may only read can't add, change or retire
  anything. Uploading a store and reading an inbox need a computer's own token
  (`server token create`), not a connector's sign-in. A memory uploaded
  under another writer's name is marked with the login that sent it.
- **Only its own store.** The server never shows clients the shared memories of
  the computer it runs on, unless you start it with `serve --with-shared`.
- **One message per request.** The MCP endpoint takes one JSON-RPC message at a
  time, as the current protocol does; a batch is refused.
- **What a remote client can't do.** Tools that touch the server's own files,
  camera, sensors or models are never offered over HTTP.
