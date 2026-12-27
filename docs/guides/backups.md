# Backups

Git keeps your agents' instructions and apps. It doesn't keep their databases (`data/`) or the files they make (`outputs/`): those are only on your computer. `tlon backup` copies them somewhere else every day, and brings them back when you need them.

Set it up once. This sends them to a private bucket on Hugging Face:

```bash
tlon backup connect hf
```

```console
AGENT          BACKUP         DATABASES  FILES  SIZE
content-bot    on             0          48     31 MB
diary          off (private)  1          2      96 KB
reading-buddy  on             1          3      412 KB

back these up to a private bucket on Hugging Face, now and every day at 03:00? [y/N] y
connected: hf://buckets/you/tlon-backups
content-bot: backed up 0 databases and 48 files (48 new or changed)
reading-buddy: backed up 1 database and 3 files (3 new or changed)
```

That's all. From now on it runs every day at 03:00, or as soon as the computer is back if it was off.

## Where copies can go

| Place | Command | What you need |
| --- | --- | --- |
| Hugging Face | `tlon backup connect hf` | The `hf` command (`uv tool install huggingface_hub`), signed in with `hf auth login`. tlon makes the bucket `you/tlon-backups`, private. |
| A folder | `tlon backup connect /Volumes/Backup/tlon` | A folder that exists: another disk, or one that something else syncs. |
| Anywhere else | `tlon backup connect --command "…"` | [Your own command](#your-own-command). |

**Hugging Face.** tlon asks the bucket whether it's private before every upload, and sends nothing unless it says so. It uses the account `hf` is signed in to, and never sees its token.

**A folder.** If the disk isn't plugged in, the backup says so and tries again the next day. The folder can't be inside an agent's folder or your tlon home.

Running `connect` again changes the place. Copies already made stay where they were.

## What's copied

- **Databases** (not [Postgres ones](databases.md#postgres), which live on a server): every SQLite database in `data/` and `outputs/`, and the ones [declared in `agent.toml`](databases.md#where-to-keep-it). Each backup makes a new copy with the date in its name, also while the agent is writing. The last 7 days with a copy are kept (`--keep 30` for more).
- **Files**: everything else in `outputs/` and `data/`. Only what's new or changed is sent. If you delete a file here, its copy stays in the backup.

These are left out: links, `.env` files, `.git`, `node_modules`, `.venv` and `__pycache__`. So is anything outside those two folders: your tlon home is a git repository with the rest, so push that somewhere too.

## Choose which agents

`connect` lists your agents and asks. To pick only some:

```bash
tlon backup connect hf --agents content-bot,reading-buddy
```

Later, turn one on or off (its copies stay):

```bash
tlon backup on diary
tlon backup off content-bot
```

Agents you make later are backed up too, unless they're private. Connect with `--no-new-agents` to decide yourself each time.

## Private agents

Some agents hold things nobody else should read, even in a private bucket. Say so in `agent.toml`:

```toml
name = "diary"
private = true
```

A private agent is only ever backed up **encrypted**: its databases, its files, and even their names. It needs a recovery key, which tlon makes for you:

```bash
tlon backup key
```

```console
7K3M-9QXR-2FHT-W8ND-5PVA-J4CE-6YBG-1SZ0
Save it somewhere safe, away from this machine: without it nobody can open the backups of private agents.
```

Then turn it on: `tlon backup on diary`.

!!! warning "Save the key"
    Put it in your password manager, or on paper. If you lose this computer and don't have the key, those backups can't be opened by anyone, tlon included.

On this computer the key is in the macOS Keychain (on Linux, in `~/.local/share/tlon/recovery-keys.json`, which only you can read).

Each encrypted copy holds everything the agent has, so 7 days of an agent with 1 GB take up 7 GB.

If you make an agent private after it was backed up, its earlier copies aren't encrypted. `tlon backup status` says so, and `tlon backup delete-plain diary` deletes them.

## See how it's going

```bash
tlon backup status
```

```console
on · hf://buckets/you/tlon-backups · as my-mac
every day at 03:00 · keeps 7 days of databases

AGENT          BACKUP     DATABASES  FILES  SIZE    LAST GOOD COPY    PROBLEM
content-bot    on         0          48     31 MB   2026-12-24 03:00  -
diary          encrypted  1          2      96 KB   2026-12-24 03:00  -
reading-buddy  on         1          3      412 KB  2026-12-24 03:00  -
```

An agent with no good copy for over 36 hours also shows it in `tlon status`. To back up now, run `tlon backup`.

## Get things back

See which copies there are:

```bash
tlon backup copies reading-buddy
```

```console
DATABASE  COPY              WHEN              SIZE    TABLES
books     20261224T020001Z  2026-12-24 03:00  380 KB  2
books     20261223T020001Z  2026-12-23 03:00  376 KB  2
3 files, 32 KB, as of 2026-12-24 03:00
```

Then restore one of them. It asks first:

```bash
tlon backup restore reading-buddy --database books --copy 20261223T020001Z
```

```console
books: the copy of 2026-12-23 03:00 (376 KB); what's there now is kept beside it
restore reading-buddy from my-mac? [y/N] y
books: restored; the one before is data/books.before-restore.db
```

Without `--database`, it restores the newest copy of every database, and the files that are missing.

- **The database you had is kept** beside the restored one, as `….before-restore`. Delete it once you're happy.
- **Files are never replaced.** Only the ones that aren't here come back.
- The agent must not be working or in a chat. If it is, tlon says so and changes nothing.

### On a new computer

1. Install tlon and get your tlon home back with git, so your agents are there.
2. Connect to the same place: `tlon backup connect hf --all`.
3. See what the old computer had. tlon lists the other computers' names after the copies:

    ```bash
    tlon backup copies reading-buddy
    ```

4. Restore from it:

    ```bash
    tlon backup restore reading-buddy --machine old-mac
    ```

For a private agent, tlon asks for the recovery key you saved.

## Your own command

tlon puts what's new in a folder, and runs your command to copy it. `{folder}` is that folder and `{agent}` is the agent's name:

```bash
tlon backup connect --command "rsync -a {folder}/ backup-server:tlon/{agent}/" --restore-command "rsync -a backup-server:tlon/{agent}/ {folder}/"
```

- The folder holds only what's new since the last good backup, so the command must **add** files, never delete the others (no `rsync --delete`).
- It runs without a shell: no pipes, no `$VARIABLES`. Put those in a script and call that.
- Anything but exit code 0 counts as failed, and everything is sent again the next time.
- tlon can't delete old copies there. That's up to you.
- Without `--restore-command`, tlon can't bring copies back: you'd copy them yourself.
- If two computers use the same place, add `{machine}` to the path.

## Stop

```bash
tlon backup disconnect
```

The copies stay where they are.

## Open a backup without tlon

The copies are ordinary files, laid out like this:

```text
my-mac/reading-buddy/databases/books/20261224T020001Z.sqlite3
my-mac/reading-buddy/files/outputs/summary.pdf
my-mac/reading-buddy/index.json
my-mac/diary/private/20261224T020002Z.tlonbackup
```

Only `.tlonbackup` files are encrypted. Each is a `.tar.gz` that this script opens with the recovery key. It needs Python and `openssl`, and nothing from tlon. Save it as `open_backup.py`:

```python
import getpass, hashlib, hmac, os, subprocess, sys

def mac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()

key = getpass.getpass("recovery key: ").strip().upper().replace("-", "").encode()
data = open(sys.argv[1], "rb").read()
salt, body, seal = data[16:48], data[48:-32], data[-32:]
root = mac(salt, key)
if not hmac.compare_digest(seal, mac(mac(root, b"tlon backup: authenticate"), data[:-32])):
    sys.exit("wrong key, or the file is damaged")
read, write = os.pipe()
os.write(write, mac(root, b"tlon backup: encrypt").hex().encode() + b"\n")
os.close(write)
subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-md", "sha256",
                "-iter", "10000", "-pass", f"fd:{read}", "-out", sys.argv[2]],
               input=body, pass_fds=(read,), check=True)
```

```bash
python3 open_backup.py 20261224T020002Z.tlonbackup diary.tar.gz
```

The file is `TLONBKP1` (8 bytes), which key locked it (8), a random salt (32), what `openssl` wrote, and an HMAC-SHA256 of all of it (32), checked before anything is decrypted.
