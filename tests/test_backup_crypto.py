"""Offline file-envelope interoperability, integrity and publication checks."""

import os
import stat
from pathlib import Path

import pytest

from gaze import backup, backup_crypto as crypto

PASSWORD = backup._password_bytes("测试口令")
MIB = 1024 * 1024


def old_envelope(data):
    # Independent V1 writer using the original one-shot protocol.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    salt, nonce = os.urandom(16), os.urandom(12)
    header = b"GAZEBK01" + salt + nonce
    key = Scrypt(salt=salt, length=32, n=32768, r=8, p=1).derive(PASSWORD)
    return header + AESGCM(key).encrypt(nonce, data, header)


@pytest.mark.parametrize("length", [0, 1, MIB, 2 * MIB + 3])
def test_roundtrip(tmp_path, length):
    src, enc, dst = (tmp_path / name for name in ("input", "sealed", "output"))
    src.write_bytes(os.urandom(length))
    events = []

    def progress(stage, done, total):
        assert total == length and 0 <= done <= total
        assert not (enc if stage == "encrypt" else dst).exists()
        events.append((stage, done))

    crypto.encrypt_file(src, enc, PASSWORD, progress)
    assert enc.read_bytes()[:8] == b"GAZEBK02"
    assert enc.stat().st_size == crypto.encrypted_size(length) == length + 52 + 16 * ((length + MIB - 1) // MIB)
    crypto.decrypt_file(enc, dst, PASSWORD, progress)
    assert dst.read_bytes() == src.read_bytes()
    assert events == [(stage, done) for stage in ("encrypt", "decrypt")
                      for done in [*range(0, length, MIB), length]]
    if os.name == "posix":
        assert stat.S_IMODE(dst.stat().st_mode) & 0o077 == 0


def test_v2_rejects_tampering_and_wrong_password(tmp_path):
    src, enc, dst = (tmp_path / name for name in ("input", "sealed", "output"))
    src.write_bytes(b"a" * MIB + b"b" * MIB)
    crypto.encrypt_file(src, enc, PASSWORD)
    crypto.encrypt_file(src, dst, PASSWORD)
    data, other = enc.read_bytes(), dst.read_bytes()
    assert data[8:24] != other[8:24]
    dst.unlink()
    first = 36 + MIB + 16
    swapped = data[:36] + data[first:-16] + data[36:first] + data[-16:]
    for bad in (data[:7], data[:-1], data[:-16], data + data, swapped,
                data[:28] + b"\xff" * 8 + data[36:], data[:first] + other[first:],
                data[:first] + data[36:first] + data[-16:],
                *(data[:i] + bytes([data[i] ^ 1]) + data[i+1:] for i in (8, 24, 36, len(data)-1))):
        enc.write_bytes(bad)
        with pytest.raises(backup.BackupError, match="密码错误或归档已损坏"):
            crypto.decrypt_file(enc, dst, PASSWORD)
        assert set(tmp_path.iterdir()) == {src, enc}
    enc.write_bytes(data)
    with pytest.raises(backup.BackupError, match="密码错误或归档已损坏"):
        crypto.decrypt_file(enc, dst, b"wrong")
    assert set(tmp_path.iterdir()) == {src, enc}


def test_legacy_stream_and_authentication_before_release(tmp_path, monkeypatch):
    enc, dst = tmp_path / "sealed", tmp_path / "output"
    plain = os.urandom(2 * MIB + 3)
    data = old_envelope(plain)
    events = []

    def progress(stage, done, total):
        assert stage == "decrypt" and not dst.exists() and total == len(plain)
        events.append(done)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", lambda self: pytest.fail("whole-file read"))
        for bad in (data[:-1], data + data, data[:-1] + bytes([data[-1] ^ 1])):
            enc.write_bytes(bad)
            with pytest.raises(backup.BackupError):
                crypto.decrypt_file(enc, dst, PASSWORD, progress)
            assert set(tmp_path.iterdir()) == {enc}
        assert len(plain) not in events
        events.clear()
        enc.write_bytes(data)
        crypto.decrypt_file(enc, dst, PASSWORD, progress)
    assert events == [0, MIB, 2 * MIB, len(plain)]
    assert dst.read_bytes() == plain


@pytest.mark.parametrize("operation", [crypto.encrypt_file, crypto.decrypt_file])
def test_no_clobber_and_cleanup(tmp_path, operation):
    src, dst = tmp_path / "input", tmp_path / "output"
    src.write_bytes(old_envelope(b"payload") if operation is crypto.decrypt_file else b"payload")

    def stop(stage, done, total):
        if done == total:
            raise OSError("sensitive detail")

    with pytest.raises(backup.BackupError) as failure:
        operation(src, dst, PASSWORD, stop)
    assert "sensitive detail" not in str(failure.value)
    assert set(tmp_path.iterdir()) == {src}

    def race(stage, done, total):
        if done == total:
            dst.write_bytes(b"keep")

    with pytest.raises(backup.BackupError):
        operation(src, dst, PASSWORD, race)
    with pytest.raises(backup.BackupError):
        operation(src, dst, PASSWORD)
    assert dst.read_bytes() == b"keep"
    assert set(tmp_path.iterdir()) == {src, dst}
