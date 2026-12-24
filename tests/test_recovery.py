"""The recovery key and the encrypted files it opens."""

import io
import json
import re
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from tests.test_backups import agent, connect, disk, rows
from tlon import backups, paths, recovery


def test_a_key_is_checked_as_typed():
    key = recovery.new()
    assert len(key) == 39 and key != recovery.new()
    assert recovery.check(key.lower().replace("-", " ")) == key
    assert recovery.check(key.replace("0", "o").replace("1", "l")) == key
    swapped = ("0" if key[0] != "0" else "2") + key[1:]
    for typo in (swapped, key[:-1], key + "A", "", None, "U" * 32, "é" * 32):
        with pytest.raises(recovery.Typo) as exc:
            recovery.check(typo)
        assert key[:9] not in str(exc.value)


@pytest.mark.parametrize("keychain", [True, False])
def test_the_key_is_made_once(tmp_path, monkeypatch, keychain):
    if not keychain:
        monkeypatch.delenv("TLON_SECURITY")
        monkeypatch.setattr(recovery.sys, "platform", "linux")
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    assert recovery.get() is None and not recovery.exists()
    key = recovery.ensure()
    assert recovery.ensure() == recovery.get() == key and recovery.exists()
    other = recovery.new()
    with pytest.raises(recovery.OtherKey):
        recovery.remember(other)
    recovery.remember(other, "old-mac")
    assert (recovery.get(), recovery.get("old-mac")) == (key, other)
    if keychain:
        calls = (tmp_path / "keychain/calls").read_text()
        assert key not in calls and other not in calls  # never on a command line
    else:
        file = tmp_path / "share/tlon/recovery-keys.json"
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
    for file in paths.home().rglob("*"):
        assert not file.is_file() or key.encode() not in file.read_bytes()


def test_openssl_never_gets_the_key_in_its_arguments_or_environment(monkeypatch):
    seen = []
    real = subprocess.Popen

    def popen(args, **kwargs):
        seen.append((args, kwargs.get("env")))
        return real(args, **kwargs)

    monkeypatch.setattr(recovery.subprocess, "Popen", popen)
    key = recovery.new()
    salt = b"\1" * recovery.SALT
    monkeypatch.setattr(recovery.os, "urandom", lambda n: salt[:n])
    recovery.unseal([key], recovery.seal(key, b"data"))
    passphrase, _ = recovery._keys(key, salt)
    assert len(seen) == 2
    for args, env in seen:
        assert env is None and key not in " ".join(args) and passphrase not in " ".join(args)


@pytest.mark.parametrize("size", [0, 1, 15, 16, 17, 3_000_000])
def test_round_trip(size):
    key, data = recovery.new(), bytes(range(251)) * (size // 251 + 1)
    data = data[:size]
    sealed = recovery.seal(key, data)
    assert recovery.unseal([recovery.new(), key], sealed) == data
    assert sealed != recovery.seal(key, data)  # a new salt each time
    if size > 100:
        assert data[:100] not in sealed


def test_changed_or_cut_files_are_never_decrypted(monkeypatch):
    key = recovery.new()
    sealed = recovery.seal(key, b"some data" * 100)
    monkeypatch.setattr(recovery, "_start", lambda *a: pytest.fail("decrypted unchecked data"))
    for at in (0, 20, 60, len(sealed) // 2, len(sealed) - 1):
        changed = bytearray(sealed)
        changed[at] ^= 1
        with pytest.raises(recovery.Damaged):
            recovery.unseal([key], bytes(changed))
    for cut in (sealed[:-1], sealed[:50], b"", sealed + b"x"):
        with pytest.raises(recovery.Damaged):
            recovery.unseal([key], cut)
    with pytest.raises(recovery.WrongKey, match="another recovery key"):
        recovery.unseal([recovery.new()], sealed)
    with pytest.raises(recovery.WrongKey, match="is locked"):
        recovery.unseal([], sealed)


def test_a_full_disk_while_encrypting_is_an_error():
    class Full(io.BytesIO):
        def write(self, data):
            if self.tell() > 1000:
                raise OSError(28, "No space left on device")
            return super().write(data)

    with pytest.raises(OSError, match="No space"):
        with recovery.sealing(recovery.new(), Full()) as stream:
            for _ in range(100):
                stream.write(b"x" * 100_000)


def test_a_reader_that_stops_early():
    key = recovery.new()
    file = io.BytesIO(recovery.seal(key, b"x" * 5_000_000))
    with recovery.opening(file, [key]) as stream:
        assert stream.read(3) == b"xxx"


def test_a_key_in_the_keychain_that_isnt_one(tmp_path):
    recovery.ensure()
    items = tmp_path / "keychain/items.json"
    data = json.loads(items.read_text())
    items.write_text(json.dumps(dict.fromkeys(data, "oops")))
    with pytest.raises(recovery.WrongKey):
        recovery.ensure()


def test_the_guides_script_opens_a_backup_without_tlon(tmp_path):
    guide = Path(__file__).parent.parent / "docs/guides/backups.md"
    script = re.search(r"```python\n(.*?)```", guide.read_text(encoding="utf-8"), re.S)[1]
    file = tmp_path / "open_backup.py"
    file.write_text(script.replace("getpass.getpass(", "input("))
    agent(tmp_path, "diary", "private")
    key = recovery.ensure()
    connect(disk(tmp_path), "diary")
    backups.run()
    sealed = next((tmp_path / "disk").rglob("*.tlonbackup"))
    out = tmp_path / "diary.tar.gz"
    command = [sys.executable, "-I", str(file), str(sealed), str(out)]
    wrong = subprocess.run(command, input=recovery.new() + "\n", capture_output=True, text=True)
    assert wrong.returncode and "wrong key" in wrong.stderr and not out.exists()
    subprocess.run(command, input=key + "\n", check=True, text=True)
    with tarfile.open(out) as tar:
        tar.extractall(tmp_path / "out", filter="data")
    assert (tmp_path / "out/files/outputs/report.txt").read_text() == "a report"
    assert rows(tmp_path / "out/databases/diary.sqlite3") == 3
