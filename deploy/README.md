# Deployment

The project runs on two machines. This folder holds the files for both, and this page says what each file does and why.

Nothing here names a real host, address or path. Those live in a `.env` file on each machine, which is never committed. The examples below use placeholders: `mcp.example.com`, `203.0.113.10`, `/srv/REPLACE_ME`.

## Two roles, kept apart

| Role | Where it runs | What it does |
|---|---|---|
| Exporter, [`exporter/`](exporter) | The website's machine | Once a day, builds `mcp.db` from the website's database and pushes it to the server host. |
| Server, [`server/`](server) | A small host of its own | Receives the file, checks it, and serves it: the MCP server with a proxy in front. |

The server is the part the internet reaches, so it is the part most likely to be broken into. It runs on its own host so that, if that happens, the intruder can take nothing from the machine the data comes from. The one thing the server host gets from that machine is `mcp.db`, which is public data anyway.

Three things make that true:

- **The server host holds no credential for the website's machine.** No key, no token, no password. Nothing that runs there can fetch anything from the other side.
- **Every connection between the two is opened by the website's machine.** It pushes. The server host only receives.
- **There is one key, and it can do one thing.** It lives on the website's machine, and on the server host it can run the receive script and nothing else.

## What is in this folder

```
exporter/
  compose.yaml        the export job, and nothing else
  export.sh           run from cron: export, then push
  push.sh             the one-way push over ssh
  .env.example        settings for the website's machine
server/
  compose.yaml        the MCP server and the proxy
  Caddyfile           what the proxy lets through
  receive_export.py   checks a pushed file, then swaps it in
  .env.example        settings for the server host
```

## The export

`exporter/compose.yaml` defines one service, `export`. It sits behind a profile, so `docker compose up -d` in that folder starts nothing. `export.sh` runs it once with `docker compose run`. The job:

1. Copies the website's current database snapshot, byte for byte, into a scratch directory that exists only in memory. SQLite never opens the website's own file, and the website's data is mounted read-only.
2. Builds the slim public database from that copy: finished games only, nflverse rows only, no play descriptions.
3. Checks the result. It must hold no banned term, its tables must agree with each other, its totals must be a plausible size, and its counts must be in line with the last export's. The job also stops if its list of banned patterns no longer matches the website's.
4. Renames the new file over `mcp.db` in the output directory and keeps the previous one as `mcp.db.prev`. If a check fails, nothing is replaced.

The container has no network at all (`network_mode: none`). It is the only part of this project that sees the website's full database, and it has no way to send it anywhere. The push is a separate step, run on the host afterwards, and it is given one file: the finished `mcp.db`. That is why the output goes to a directory on the host and not to a Docker volume: the push can read it without being root.

`export.sh` reads its settings from the `.env` file beside it. It reads the file as text and never runs it. An environment variable of the same name wins, so `PUSH_TARGET= ./export.sh` runs one export without pushing. While `PUSH_TARGET` is empty, nothing is sent and the export still runs.

| Exit code of `export.sh` | Meaning |
|---|---|
| 0 | Exported, and pushed if a push is configured. |
| 2 | Export: a banned term, or the banned-pattern list has drifted from the website's. |
| 3 | Export: the result looked wrong. A person should look. |
| 75 | Export: the source was not readable just now. The next run tries again. |
| 76 | The export was fine but the push did not finish. The next run sends the file again. |

## How the file crosses

`push.sh` sends `mcp.db` on standard input over plain ssh. The server host has already decided what the key may run. The key's line in `authorized_keys` there looks like this:

```
restrict,from="203.0.113.10",command="/usr/local/bin/receive-export /srv/REPLACE_ME/data" ssh-ed25519 AAAA... mcp-push
```

- `command=` forces the receive script. Whatever the client asks to run is ignored.
- `restrict` switches off everything else a key can normally do: a terminal, port forwarding, agent forwarding, X11 forwarding and `~/.ssh/rc`.
- `from=` accepts the key only from the exporter's address.

`push.sh` does send one fixed word as the command, `receive-export`, which the forced command ignores. It is there for the day `command=` is missing from that line. With no word at all, sshd would start the account's shell and feed it the database as input. With the word, the far side fails on a command it cannot run, and nothing reads the file.

The client is held just as tightly. Every setting is on the ssh command line and no configuration file is read (`-F /dev/null`), so nothing else on the machine can change them:

- **One key, no fallbacks.** Only the push key is offered: no agent, no default keys, no passwords, no prompts.
- **One host.** The server host's key is pinned in a `known_hosts` file that holds nothing else. An unknown or changed host key ends the push. ssh never asks, and never saves a key.
- **One file, nothing else.** No forwarding in either direction, no terminal, no local command, and no shared connection left open for something else to use.
- **A time limit.** The whole push runs under `timeout` (120 seconds unless set otherwise), and ssh gives up on a host that goes quiet.

`push.sh` refuses to start (exit 78) if a setting is missing or malformed, if the file to send is missing, empty or a symbolic link, if the key or the `known_hosts` file is missing, or if the key file is open to group or others. Otherwise its exit code is the one ssh or `timeout` gives, which is the receive script's when the connection got that far.

The answer that comes back is the one thing the server host can send to the website's machine. `push.sh` cuts it to 2,048 bytes and to plain printable characters before it reaches the log. A server host that has been taken over can therefore not fill that log, and cannot write terminal control characters into it.

`PUSH_AS` is recommended. When it names a local user, `export.sh` runs the push as that user through `sudo -n -u`. The ssh client is the one program in the job that talks to another host, and this keeps it from running as the user that runs cron and Docker. It also means the push can send nothing that user cannot read.

Why this, and not something more usual:

- **Not rsync, scp or sftp.** Each needs a helper program or subsystem on the server host, which the key would have to be allowed to run, and the client would then tell that program what to write and where. Here the key runs one script, and the script decides.
- **Not object storage.** A bucket would add a third service and a credential on each machine, and the server host would have to go and fetch the file. Here it holds no credential and only receives.

## What the receive script checks

`server/receive_export.py` is installed on the server host as `/usr/local/bin/receive-export`. It uses the Python standard library only, because the server host has no copy of this project's code. It acts on its own arguments and on the bytes it is sent, and it reads no environment variable.

In order:

1. **One at a time.** It takes a lock in the data directory. If another upload is being received it stops (exit 75).
2. **Tidy up.** It removes any temporary file that a killed run left behind. These files are only made while the lock is held, so any that exist belong to runs that are dead.
3. **Receive.** It copies standard input to a temporary file that only the receiving account can read. It refuses an upload over 64 MiB, an empty one, and one that has not fully arrived within 180 seconds.
4. **Unchanged?** If the bytes are the ones already being served, it answers `unchanged` and stops.
5. **Is it a whole, healthy export?**
   - It starts with the SQLite header and is exactly as long as that header says. A dropped connection is the likeliest failure there is, and SQLite's integrity check alone does not catch every one: it passes a copy of the test fixture with its last byte missing.
   - It opens read-only, with `trusted_schema` off and with limits on the work it can cost (see below).
   - `meta`, `games`, `touchdowns`, `players`, `seasons` and `teams` exist as ordinary tables. A view or a virtual table does not count.
   - It holds tables and indexes and nothing else. A view, a trigger or a virtual table anywhere in the file is refused, because any of them could make a later query do something other than read a row.
   - `PRAGMA integrity_check` answers `ok`.
   - `meta` holds `schema_version`, `exported_at` and `data_through`. `exported_at` is a UTC time, and it is not more than 10 minutes ahead of the server host's clock.
   - `games`, `touchdowns`, `players`, `seasons` and `teams` each hold at least one row.
   - The tables the server reads whole are small: at most 100 rows in `meta`, and 1,000 each in `teams` and `seasons`.
6. **Is it a sensible successor?** Compared with the file being served, `exported_at` must be later, `schema_version` must be the same, and `games`, `touchdowns` and `players` must each keep at least 90% of their rows. If the file being served cannot be read as a database, the upload is refused so that a person looks.
7. **Swap.** The checked file is made readable to the server (mode 0644) and flushed to disk, the old file is kept as `mcp.db.prev`, and the new one is renamed over `mcp.db`. The rename is atomic: a reader that has the old file open keeps reading it, and the next open sees the new one.

A refused upload changes nothing. The temporary file is removed and `mcp.db` is left as it was.

The script answers with one line. The line travels back over ssh into the exporter's log, and also goes to syslog on the server host:

```
[receive-export 2026-01-31T12:00:00Z] published exported_at=... data_through=... games=... touchdowns=... players=... bytes=...
[receive-export 2026-01-31T12:00:00Z] unchanged exported_at=...
[receive-export 2026-01-31T12:00:00Z] REFUSED: <reason>
```

| Exit code of the receive script | Meaning |
|---|---|
| 0 | Published, or unchanged. |
| 3 | Refused. A person should look. |
| 64 | Called wrongly. |
| 75 | Busy, timed out, or stopped by a signal while the upload was arriving. A later push may succeed. |

The file arrives from another machine, so the script treats it as possibly hostile. Limits bound what checking it can cost, and what serving it would cost afterwards:

- **Work.** A count of the steps SQLite takes, and 60 seconds of processor time, enforced by the kernel.
- **Memory.** A file far under the size limit can describe a schema that takes gigabytes just to load, and the server opens the file for every call. SQLite is told to stop at 16 MiB (a full export needs under 4), and a file it cannot read inside that is refused. On Linux the kernel also holds the whole process to 512 MiB. No single value SQLite builds may pass 1 MB.

A run the kernel ends outright prints no line. The processor-time limit is the designed case, and a kill for any other reason looks the same. Nothing is published, and the next run removes the temporary file. Text taken from the file is reduced to plain characters before it is printed, so a file cannot add lines of its own to a log. An error the script did not expect is reported by its type only, never as a traceback.

Two options exist for a person running the script by hand, with the file on standard input: `--accept-schema-change` and `--accept-shrink`. The second also replaces a served file that cannot be read. Neither belongs in the forced command. Run it as the receiving account, so that the files stay owned by it:

```bash
receive-export --accept-shrink /srv/REPLACE_ME/data < new.db
```

## When something fails

Whatever fails, the server keeps serving the file it has. Nothing is restarted, and no call in flight is disturbed.

| What failed | What happens |
|---|---|
| The export (exit 2, 3 or 75) | Nothing is replaced on the website's machine. `export.sh` still pushes the file that is there, which is the last good one. The server host answers `unchanged`, or publishes the file if an earlier push never arrived. `export.sh` exits with the export's code. |
| The push (no connection, or the time ran out) | Usually nothing changes on the server host. If the connection is lost after the whole file has arrived, the receive script still finishes and may publish it. The exporter cannot see that, so it reports 76 either way, and the next run is then answered `unchanged`. |
| The receive script refuses the file | Nothing changes on the server host. The reason is in the exporter's log and in syslog on the server host. `export.sh` exits 76. |

When the export and the push both fail, the export's code is the one `export.sh` exits with.

The push runs after every export, good or bad, as long as there is a file to send. So a failed push needs no retry logic of its own: the next run repeats it.

If new files stop arriving, `/healthz` says so. It answers 200 while the newest export is under 36 hours old and 503 after that. The setting is `ATD_STALE_AFTER_HOURS`, default 36, in [`config.py`](../src/alltouchdowns_mcp/config.py). The server container's health check asks `/healthz`, so Docker reports the container as unhealthy, and the proxy passes `/healthz` through, so a monitor outside can see it too. The server still answers tool calls from the old file. "Unhealthy" here can mean "the data is old", not only "the server is down".

## The front door

The proxy is the only thing on the server host that the internet reaches. It is Caddy, from the official image, pinned by tag and by digest. `server/Caddyfile` belongs to no one host: the hostname comes from `MCP_HOSTNAME`, and a request for any other name is not passed on.

- **The operator supplies the certificate.** `origin.pem` and `origin.key` sit in a directory that is mounted read-only. Automatic HTTPS is off, so the proxy never asks a certificate authority for anything, and no port 80 is open. The admin API is off as well. A new certificate or Caddyfile takes effect when the container is restarted.
- **One port.** The proxy listens on 8443 inside the container, which needs no privilege, and the host publishes 443 to it, TCP only. It speaks HTTP/1.1 and HTTP/2. HTTP/3 is switched off, since it would need UDP.
- **Only what the server has a use for gets through:**

| Request | What the proxy does |
|---|---|
| `POST` to `/mcp` or `/auth/mcp` | Passes it to the server. A body over 64,000 bytes is refused with 413. |
| Any other method on those two paths | Answers 405 with `Allow: POST`. |
| `GET`, `HEAD` or `OPTIONS` on `/healthz`, `/.well-known/oauth-protected-resource` or `/.well-known/oauth-protected-resource/auth/mcp` | Passes it to the server. |
| Everything else | Answers 404. |

Paths are compared exactly: `/mcp/` is not `/mcp`. While the server container restarts, a call waits up to five seconds for it. Only a connection that could not be made is tried again, so no call is sent to the server twice. A call that has not begun to answer after 15 seconds is given up on.

**No access log.** An access log would record caller addresses, and this project never logs those. Leaving the access log out is not quite enough. When a request fails with a 5xx, Caddy writes it to its error log in full, caller address and headers included, and the reverse proxy does the same when an answer breaks off half way. Both of those logs are switched off too. The cost is that a 502 or 504 leaves no line in the proxy's log. The server's own log and its health check are where an outage shows.

## Container hardening

All three containers run as a fixed unprivileged user, on a read-only root filesystem, with every Linux capability dropped and `no-new-privileges` set. Each has hard ceilings on CPU, memory and process count, and a capped log.

| | Export job | MCP server | Proxy |
|---|---|---|---|
| User | 10001 | 10001 | 10002 |
| CPU | 0.5, at the lowest priority | 0.75 | 0.5 |
| Memory, with no swap beyond it (see the note on swap below) | 256 MB | 256 MB | 128 MB |
| Processes | 128 | 128 | 128 |
| Network | None | The project's own bridge network. No published port. | The same network. Host port 443. |
| Mounted from the host | The website's data and its banned-pattern file, both read-only. The output directory, writable. | The data directory, read-only. | The Caddyfile and the certificate directory, both read-only. |
| Writable, in memory only | `/scratch` (96 MB), `/tmp` | `/tmp` | `/data`, `/config` |

- **The export job must never slow the website down.** That is what the lowest CPU priority is for: under load, everything else on that machine wins.
- **The server mounts the data directory, never the single file.** A new database arrives by renaming a file over `mcp.db`, and a container that had only the file mounted would go on reading the old one.
- **The server and the proxy run as different users, and neither has the other's files mounted.** The certificate key is in the proxy's container only, and the database in the server's only.
- **A mistyped path is an error.** Every bind mount sets `create_host_path: false`. Without it Docker would quietly create an empty directory owned by root.
- **Images are pinned.** The project's image is pinned by commit (`MCP_IMAGE_TAG`), and the proxy's by tag and digest. Dependabot proposes a new proxy image when one is published.
- **The server stays in a container that the proxy reaches over the bridge network.** Its per-caller rate limit believes the header a CDN sets with the caller's address (`CF-Connecting-IP`) only when the connection comes from a private address, which the proxy's address on that network is. On the host's loopback address uvicorn would trust proxy headers and replace that address first. The header would then be ignored, and the limit would count the machines that relay the requests instead of the callers.

**"No swap" needs one more file on a host that has swap.** The compose files set `memswap_limit` equal to `mem_limit`, which asks Docker to allow no swap. Docker's systemd cgroup driver is the default on a host with cgroup v2, such as Ubuntu 24.04. Under that driver, unless runc has the fix that came in 1.6.0, the setting does not last. runc writes it into the container's cgroup but never tells systemd, and the next `systemctl daemon-reload` puts the swap limit back to unlimited. Package upgrades run one, so it happens without anyone asking. The CPU, memory and process ceilings are handed to systemd and are not affected. On a host with no swap there is nothing to fix until swap is added. On a host with swap, a container at its memory ceiling would be pushed into swap instead of being stopped there. The cure is a systemd drop-in, `/etc/systemd/system/docker-.scope.d/90-no-swap.conf`, followed by one `systemctl daemon-reload`:

```ini
[Scope]
MemorySwapMax=0
```

The file applies to every Docker container on the host, when a container starts and at every reload. That suits the server host, which runs nothing else. On the website's machine it would take swap away from the website's own containers too, so it is not a setup step there. The export job can do without it: each run is a new container, which starts with a swap limit of zero, and only a reload during that run could lift it. The file sets a default, not a ceiling: Docker gives a container with a memory limit and no swap limit as much swap as memory, and that container keeps it until the next reload. So keep `memswap_limit` equal to `mem_limit`. systemd's release notes say a drop-in like this is allowed from version 252 on. This one was measured on 255, which Ubuntu 24.04 has, and on nothing older. To see what is in force, read each running container's limit, then read it again after a `systemctl daemon-reload`. Do the reload only with the file in place: without it, that reload is what lifts the limit. Every line should say `0`:

```bash
for id in $(docker ps -q --no-trunc); do cat "/sys/fs/cgroup$(systemctl show "docker-$id.scope" -p ControlGroup --value)/memory.swap.max"; done
```

The upstream report is [opencontainers/cgroups#74](https://github.com/opencontainers/cgroups/issues/74).

## Setting it up

An outline, with placeholders. It assumes Ubuntu 24.04 on the server host, with Docker Engine 25 or later and Compose v2 (the health check uses `start_interval`). The receive script needs Python 3.11 or later at `/usr/bin/python3`, built against SQLite 3.37 or later. Ubuntu 24.04 has 3.12 and 3.45.

### On the server host

1. **An account for the push to sign in as**, for example `mcp-push`. No password, no sudo, no other key. It needs an ordinary login shell, because sshd runs the forced command through it.
2. **The data directory**, for example `/srv/REPLACE_ME/data`, owned by that account and readable by everyone (mode 0755). The receive script writes there. The server, as uid 10001, only reads. Docker will not create it.
3. **The receive script**: copy `server/receive_export.py` to `/usr/local/bin/receive-export`, owned by root, mode 0755.
4. **The key's one line** in that account's `~/.ssh/authorized_keys`: the public half of the push key (made on the website's machine, below), with `restrict`, `from=` and `command=` as shown under "How the file crosses". `~/.ssh` must be mode 0700 and `authorized_keys` mode 0600, both owned by the account, and its home directory must not be writable by others, or sshd ignores the file. `from=` must be the address the server host sees the connection come from. If the first push says `Permission denied (publickey)`, the server host's auth log says which of these it was.
5. **The certificate**: a directory holding `origin.pem` and `origin.key`. The proxy, as uid 10002, must be able to read both. Nobody else needs to read the key. The certificate's names must include `MCP_HOSTNAME`. The proxy loads a certificate for another name without complaint and then fails every handshake, with nothing in its log, so check this first if the proxy is up and every connection fails in TLS.
6. **The settings**: `compose.yaml` and `Caddyfile` in one directory, with a `.env` beside them made from `server/.env.example`. Sign-in needs all three `ATD_AUTH_` values or none: with one or two set, the server refuses to start. The example leaves all three commented out.
7. **The firewall**: see the rules below.
8. **If the host has swap, or may be given some later**: the one-file drop-in described under "Container hardening", so that the containers' "no swap" setting holds.

### On the website's machine

1. **The key pair**, made on this machine, with no passphrase because nobody is there to type one:

   ```bash
   ssh-keygen -t ed25519 -N "" -C mcp-push -f /srv/REPLACE_ME/push_key
   ```

   The private half never leaves this machine. It must be mode 0600 and owned by the user the push runs as. The public half goes into step 4 above.
2. **The pinned host key**: a file with one line, holding the server host's address as written in `PUSH_TARGET` and then its public host key. Read that key on the server host itself (`/etc/ssh/ssh_host_ed25519_key.pub`), not over the network:

   ```
   203.0.113.20 ssh-ed25519 AAAA...
   ```

   When the port is not 22 the address is written `[203.0.113.20]:2222`. If the public name points at a CDN, `PUSH_TARGET` must name the server host by an address that reaches it directly.
3. **The output directory**, for example `/srv/REPLACE_ME/mcp-export`, owned by uid 10001, mode 0755, and kept for this alone. The export puts its lock file and the previous copy beside `mcp.db`. Docker will not create it.
4. **The settings**: `compose.yaml`, `export.sh` and `push.sh` in one directory, with a `.env` beside them made from `exporter/.env.example`. Keep every line a plain `KEY=value`. The two paths for the push must be absolute and without spaces.
5. **With `PUSH_AS`**, that user needs to read `push.sh`, the key, the `known_hosts` file and `mcp.db`. The user that runs cron must be able to run `push.sh` as that user without a password and pass the push settings through (`sudo --preserve-env`).
6. **cron**: `export.sh`, once a day.

### The first run

1. On the website's machine, run `./export.sh` by hand. The receive script's line should say `published`, followed by `push finished`. If what comes back is not a `[receive-export ...]` line, the forced command is not in place: look at the key's line in `authorized_keys` before trying again.
2. On the server host, `docker compose up -d`. Start it only now. The server reads the season range from the database when it starts, and will not start without a file.
3. Ask `https://mcp.example.com/healthz`. It should answer 200.
4. On the server host, if the swap drop-in is in place, run the read-back under "Container hardening". Every line should say `0`.

## Rules for the operator

The files cannot enforce these. The arrangement depends on them.

- **Never forward an ssh agent to the server host.** No `ssh -A`, no `ForwardAgent yes`. While an agent is forwarded, anything running on the server host can use the operator's keys, including one that opens the website's machine. For as long as the session lasts, that hands the server host the very credential it must never hold.
- **Never copy another site's certificate key to the server host.** The certificate there should cover the MCP hostname and nothing else. A key that also covers the website would let whoever takes the server host pass for the website.
- **Keep the firewall narrow, at the hosting provider.** Port 443 only from the CDN's published address ranges. Port 22 only from the exporter's address, plus an address for administration if the host is administered over ssh. Docker opens a published port with firewall rules of its own, which ufw does not cover, so a rule on the host alone is not enough. This is more than tidiness. The proxy passes the CDN's caller-address header on as it arrives, so anyone who could reach port 443 directly could forge it and get a fresh per-caller allowance with every request. The limit on all callers together would still hold. The address ranges are half of this protection and the hostname is the other half: the ranges are shared by every customer of the CDN, and it is the proxy answering to one name, with the server checking the same name again, that keeps other customers' traffic out.
- **The website's machine accepts nothing from the server host.** No port there should be open to the server host's address, on any network. If the two share a provider's private network, the provider's firewall in front of the website's machine must not admit that network to the website's ports. The push may travel over such a network: `PUSH_TARGET`, the pinned host line and `from=` then use the private addresses, and the rule still holds in the other direction.
- **The push key stays where it was made.** To replace it, make a new pair on the website's machine and change the line in `authorized_keys`.
- **Keep the `--accept` options out of the forced command.** They are for a person who has looked at the file.

## What this does not do

The protection runs one way. It keeps a break-in on the server host away from the website's machine. It does not protect the server from the website's machine: whoever controls that machine holds the push key and can publish any file that passes the checks above. Those checks stop a file that is broken, cut short, older, or suddenly much smaller. They cannot tell whether its contents are true.

## How these files are checked

- **`uv run pytest`** runs both shell scripts under bash, with stand-ins for docker, ssh, timeout and sudo ([`tests/test_deploy_exporter.py`](../tests/test_deploy_exporter.py)). It also runs the receive script as a real process against the fixture database and against broken copies of it ([`tests/test_receive_export.py`](../tests/test_receive_export.py)). Every file those tests send is small and of a fixed size. None of them is an endless stream, so a limit that stopped working fails a test and does nothing worse.
- **CI** lints the scripts with shellcheck, reads both compose files with their example settings, and has the pinned proxy image validate the Caddyfile, started the way the compose file starts it. It runs the receive script's tests a second time under the system's own Python and SQLite, which is what the server host uses.
- **Before an image is published**, the image workflow starts the server from `server/compose.yaml` and waits for its health check. It then puts the proxy in front and sends real requests to try each rule in the Caddyfile, including that a failed request leaves no caller address in the proxy's log.

No automated test opens an ssh connection between two hosts. The first push by hand is the test of that. No automated test reads a swap limit on a real host either. The read-back under "Container hardening" is the test of that.
