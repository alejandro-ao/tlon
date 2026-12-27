# Use your phone

Your agents live on your computer. With remote access on, the tlon app on your iPhone can reach them there: read what they did, chat, start runs, and pick up a conversation where you left it.

Here's all of it, on the computer:

```bash
tlon service install
tlon remote on
tlon remote pair
```

The rest of this page explains each step, and what you're agreeing to.

!!! warning "A paired phone is as good as your keyboard"
    Agents run commands on your computer, and a paired phone can ask them to. Pair only phones that are yours and have a passcode, and [remove](#remove-a-phone) one as soon as you lose it. A few things only work on the computer itself: pairing phones, the backups' recovery key, and connecting [databases](databases.md#postgres).

## 1. Keep tlon running

```bash
tlon service install
```

Your phone talks to `tlon serve`. tlon-app starts one while it's open; this keeps one running when it isn't, from the moment you log in. See [`tlon service`](../reference/cli.md#tlon-service-action).

## 2. Turn it on

```bash
tlon remote on
```

```console
remote access is on, port 7443
a paired phone can do what you can do in tlon-app, and agents run commands on this machine: pair only your own
pair one with `tlon remote pair`
```

Until you do this, `tlon serve` can't be reached from the network at all. From now on it listens on port 7443 (`--port` picks another), encrypted, for paired phones only.

Is your Mac's firewall on? It turns phones away until you allow `python`, the program tlon runs in, and that allows every other script that Python runs too. [Tailscale](#through-tailscale) needs no such exception.

## 3. Pair your phone

```bash
tlon remote pair
```

```console
tlon://pair?v=1&n=my-mac&p=7443&a=my-mac.local&a=192.168.1.20&f=mZ0v…&c=pX3…
open this on your phone within 5 minutes; it works once, for whoever has it
```

That link is what the app scans as a QR code. tlon doesn't draw one in the terminal, but a tool such as `qrencode` does:

```bash
tlon remote pair | qrencode -t ansiutf8
```

Scan it with the app on your phone. Don't send the link through a chat or a note: for 5 minutes, whoever opens it first is paired. Check who that was:

```bash
tlon remote devices
```

```console
ID            NAME      PAIRED            LAST SEEN
3f9c0a1b2c4d  My phone  2026-12-25 11:00  now
```

## Away from home

At home, your phone finds the computer on the Wi-Fi. Elsewhere, both need a private network between them: [Tailscale](#through-tailscale), or another VPN such as WireGuard, running on the computer before you pair, so its address is in the code.

Don't forward the port on your router. It's built to hold up against strangers, but there's no reason to let the whole internet try.

The computer must be awake: a sleeping Mac answers nobody.

## Through Tailscale

With [Tailscale](https://tailscale.com) on the computer and the phone, tlon needn't be open to the network at all: it listens on the computer itself, and Tailscale passes on what your own devices send. It works the same at home and away, and with the Mac's firewall on.

```bash
tlon remote on --local
```

```console
remote access is on, port 7443 on this machine only
let phones reach it through Tailscale: tailscale serve --bg --tcp=7443 tcp://127.0.0.1:7443
a paired phone can do what you can do in tlon-app, and agents run commands on this machine: pair only your own
pair one with `tlon remote pair`
```

Run the command it shows:

```bash
tailscale serve --bg --tcp=7443 tcp://127.0.0.1:7443
```

Then [pair your phone](#3-pair-your-phone). The code holds only the computer's Tailscale addresses, since no other would work. `--bg` keeps it going after a restart; `tailscale serve status` shows it, and `tailscale serve --tcp=7443 off` ends it.

The connection stays encrypted from the phone to tlon: Tailscale passes it on without opening it.

- **Another port.** Tailscale can answer on one port and tlon listen on another. Tell tlon which one phones use, so new codes have it:

    ```bash
    tlon remote on --local --port 7444 --phone-port 7443
    tailscale serve --bg --tcp=7443 tcp://127.0.0.1:7444
    ```

- **Another address.** `--phone-address` puts an address or a name in the code instead of those tlon finds, such as the computer's name in Tailscale. Repeat it for more. `--phone-address auto` and `--phone-port auto` go back to what tlon finds.
- **Back to the network.** `tailscale serve --tcp=7443 off`, then `tlon remote on --no-local`.

Phones you paired keep working if the address and port they know still answer; otherwise remove them and pair them again.

## Remove a phone

```bash
tlon remote remove 3f9c0a1b2c4d
```

```console
removed 3f9c0a1b2c4d: it can't connect any more
```

Whatever it had open ends at once. What it had already started, such as a run, goes on. `tlon remote off` closes the door for every phone, and keeps them paired for when you turn it on again.

## What keeps others out

- **Encryption both ends can trust.** The link holds the fingerprint of this computer's certificate, and your phone accepts no other. Nobody in between can read or change anything.
- **A secret per phone.** Each phone gets its own long random token. The computer keeps only a hash of it, so reading tlon's files doesn't let anyone in.
- **A code that hardly exists.** It works once, for 5 minutes, and 5 wrong tries end it.
- **No web pages.** A site open in a browser can't use this, even on your own network.
- **Some things stay at the computer.** Turning remote access on or off, pairing, removing phones and showing your [backups' recovery key](backups.md#private-agents) can't be done from a phone.

## If your phone can't connect

1. `tlon remote status` on the computer: it should say it's on, with its addresses.
   "Nothing is listening" comes with the reason, such as another program using the port. That can be Tailscale: use [`--local`](#through-tailscale).
2. Is the computer awake, and on the same Wi-Fi or VPN as the phone? Some guest and office networks keep devices apart; use a VPN there.
3. Is a firewall in the way? On a Mac, open System Settings › Network › Firewall › Options, and set `python` (the one `tlon serve` runs in) to "Allow incoming connections". `tlon remote status` can't see this: it says it's on while the firewall turns phones away. If that doesn't help, or you'd rather not allow it, go [through Tailscale](#through-tailscale).
4. Through Tailscale? `tailscale serve status` should show the port, passed on to `127.0.0.1` and the port tlon listens on, and Tailscale must be on on the phone.
5. New address, port or VPN since you paired? Remove the phone and pair it again.

If two `tlon serve` are running (tlon-app's and the service's), the first one has the port, and phones see the chats open in that one. The other takes over when it stops.

The details, for people writing an app, are in the [API reference](../reference/api.md#over-the-network).
