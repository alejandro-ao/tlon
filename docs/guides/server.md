# Run on a server

Your agents don't have to live on your Mac. Put tlon on a Linux server you can reach over SSH, and the agents there run their jobs around the clock, while tlon-app on your Mac chats with them as if they were local.

Here's the whole setup, on the server:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uv tool install git+https://github.com/alejandro-ao/tlon
~/.local/bin/tlon service install
```

The rest of this page explains each step, and how the app (or you) connects.

## What you need

- **A Linux server with systemd** (Ubuntu, Debian, Fedora and most others) and an account you can `ssh` into with a key. Nothing needs root, except possibly turning on lingering (below).
- **git** on the server, with your name and email set (`git config --global user.name "…"` and `user.email`): tlon and the agents commit, and git refuses to without them. Set them before the first `tlon` command, which creates the tlon home with a first commit.
- **A harness on the server**, signed in there: [Tau](https://github.com/huggingface/tau), [pi](https://pi.dev) or [Claude Code](https://claude.com/claude-code). tlon never copies your sign-ins from the Mac; sign in on the server itself, for example with `ssh -t myserver claude`, then `/login`.

## 1. Install tlon

```bash
ssh myserver
curl -LsSf https://astral.sh/uv/install.sh | sh      # skip if uv is there
~/.local/bin/uv tool install git+https://github.com/alejandro-ao/tlon
~/.local/bin/tlon --version
```

```console
tlon 0.1.0
```

To update later: `uv tool upgrade tlon`, then `tlon service restart`.

!!! tip "Use the full path over SSH"
    uv installs `tlon` in `~/.local/bin`. A login shell finds it, but a command sent straight over SSH (`ssh myserver tlon …`) usually doesn't: on most distributions, that shell skips the files that add `~/.local/bin` to `PATH`. So from another machine, call it by its full path, as the app does:

    ```bash
    ssh myserver '~/.local/bin/tlon service status'
    ```

## 2. Start tlon serve as a service

```bash
~/.local/bin/tlon service install
```

```console
tlon serve: active (installed and started)
unit: ~/.config/systemd/user/tlon-serve.service (enabled)
url: http://127.0.0.1:7777/api/v1 (token in ~/.tlon/.cache/serve.json)
```

This makes `tlon serve` a systemd user service: it keeps running after you disconnect, restarts if it crashes, and starts again when the server reboots. Running the command again is safe; it only reports. `tlon service status`, `stop`, `start`, `restart` and `uninstall` do what they say. See [`tlon service`](../reference/cli.md#tlon-service-action) for the options and the `--json` output.

The server still listens on `127.0.0.1` only, with a token: nothing new is open to the network. You reach it through SSH. (To use your phone with a server's agents, turn on [remote access](remote.md) there.)

### Lingering

A user's systemd services stop when the user logs out, unless **lingering** is on. `tlon service install` turns it on when the server allows you to; otherwise it warns:

```console
warning: lingering is off, so tlon serve stops when you log out and doesn't start at boot; turn it on with `sudo loginctl enable-linger alice`
```

Run that once, as someone with `sudo`. Scheduled jobs need it too.

### Tools and PATH

The service runs with the `PATH` of your login shell, read when you install it, so it finds the harnesses you installed with uv, npm and the like. If you install a harness somewhere new later, run `tlon service install` again: it updates the service and restarts it.

## 3. Connect from your Mac

In tlon-app, add the server by its SSH name (the `Host` in your `~/.ssh/config`, or `user@host`). The app uses your own `ssh`, so your keys, `ssh-agent`, `ProxyJump` and the rest of your SSH config apply. It then:

1. installs tlon if it's missing, and runs `~/.local/bin/tlon service install --json`;
2. reads `~/.tlon/.cache/serve.json` for the port and token;
3. forwards a local port to the server's with `ssh -N -L`, and talks to the API through it.

Because the server keeps running on its own, the app can disconnect and reconnect, and other clients can connect too.

### By hand

The same steps from a terminal:

```bash
ssh myserver cat .tlon/.cache/serve.json
```

```console
{"url": "http://127.0.0.1:7777/api/v1", "token": "q0d…", "api": "v1", "pid": 41234}
```

```bash
ssh -N -L 7777:127.0.0.1:7777 myserver &
curl -H "Authorization: Bearer q0d…" http://127.0.0.1:7777/api/v1/server
```

```console
{"hostname": "myserver", "os": "linux", "home": "/home/alice", "version": "0.1.0"}
```

The local port can be any free one (`-L 9000:127.0.0.1:7777`): the server accepts any port in the `Host` header, as long as the name is `127.0.0.1` or `localhost`.

An agent's [server apps](../reference/agent-toml.md#appsid) run on the server too, each on a port of the server's own `127.0.0.1`: the app forwards that port the same way to show one.

## 4. Agents and jobs on the server

Everything else works as on a Mac. `tlon new` on the server (or New agent in the app) creates an agent in the server's `~/.tlon`, and its jobs run as systemd timers (see [Scheduled jobs on Linux](jobs.md#on-linux)). Files the agents write stay on the server; the app opens them through the API.
