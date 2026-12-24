"""File envelopes for disk-backed backups. Destinations must be new files.

V2: 36-byte header, fixed 1 MiB records (last may be short), then an
authenticated empty terminal record. Each record includes its own 16-byte
tag. The sequence number is implicit; no untrusted per-record lengths.
"""

from __future__ import annotations

import os
import stat
import struct
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

MAGIC = b"GAZEBK02"
OLD_MAGIC = b"GAZEBK01"
_HEADER = struct.Struct(">8s16s4sQ")  # magic, salt, nonce prefix, plaintext size
_CHUNK = 1024 * 1024
_TAG = 16
_Progress = Callable[[str, int, int], None]


def encrypted_size(total: int) -> int:
    """Exact V2 disk usage in bytes, excluding filesystem allocation overhead."""
    return _HEADER.size + total + _TAG * (1 + (total + _CHUNK - 1) // _CHUNK)


def _key(password: bytes, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password)


def _read(source: BinaryIO, size: int) -> bytes:
    data = source.read(size)
    if len(data) != size:
        raise ValueError
    return data


def _legacy(source, output, password, header, total, progress):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    # V1 uses the last 12 bytes of the header as one nonce. Plaintext from
    # update() must stay private until finalize_with_tag() succeeds.
    cipher = Cipher(algorithms.AES(_key(password, header[8:24])), modes.GCM(header[24:]))
    decryptor = cipher.decryptor()
    decryptor.authenticate_additional_data(header)
    for start in range(0, total, _CHUNK):
        block = _read(source, min(_CHUNK, total - start))
        output.write(decryptor.update(block))
        if progress and start + len(block) < total:
            progress("decrypt", start + len(block), total)
    output.write(decryptor.finalize_with_tag(_read(source, _TAG)))


def _records(source, output, password, header, total, stage, progress):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _, salt, prefix, _ = _HEADER.unpack(header)
    cipher = AESGCM(_key(password, MAGIC + salt))
    encrypt = stage == "encrypt"
    transform = cipher.encrypt if encrypt else cipher.decrypt
    done = index = 0
    while True:
        size = min(_CHUNK, total - done)
        counter = index.to_bytes(8, "big")
        aad = header + counter + (b"\x01" if not size else b"\x00")
        block = _read(source, size if encrypt else size + _TAG)
        output.write(transform(prefix + counter, block, aad))
        if not size:
            return
        done += size
        index += 1
        if progress and done < total:
            progress(stage, done, total)


def _process(src: Path, dst: Path, password: bytes, stage: str, progress: _Progress | None):
    from .backup import BackupError

    try:
        if not password or os.path.lexists(dst):
            raise ValueError
        with tempfile.TemporaryDirectory(dir=dst.parent) as private:
            with src.open("rb") as source, tempfile.NamedTemporaryFile(dir=private, delete=False) as output:
                temporary = Path(output.name)
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError
                legacy = False
                if stage == "encrypt":
                    total = info.st_size
                    header = _HEADER.pack(MAGIC, os.urandom(16), os.urandom(4), total)
                    output.write(header)
                else:
                    header = _read(source, _HEADER.size)
                    magic, _, _, total = _HEADER.unpack(header)
                    legacy = magic == OLD_MAGIC
                    if legacy:
                        total = info.st_size - _HEADER.size - _TAG
                        if total < 0:
                            raise ValueError
                    elif magic != MAGIC or encrypted_size(total) != info.st_size:
                        raise ValueError
                if progress and total:
                    progress(stage, 0, total)
                if legacy:
                    _legacy(source, output, password, header, total, progress)
                else:
                    _records(source, output, password, header, total, stage, progress)
                if source.read(1):
                    raise ValueError
                output.flush()
                os.fsync(output.fileno())
            if progress:
                progress(stage, total, total)
            # Unlike replace/rename, link fails atomically if dst appeared
            # while streaming. Never fall back to an overwriting operation.
            os.link(temporary, dst)
    except ImportError:
        raise BackupError("加密备份需要安装 cryptography") from None
    except Exception:
        message = "备份加密失败" if stage == "encrypt" else "备份密码错误或归档已损坏"
        raise BackupError(message) from None


def encrypt_file(src: Path, dst: Path, password: bytes, progress: _Progress | None = None) -> None:
    _process(src, dst, password, "encrypt", progress)


def decrypt_file(src: Path, dst: Path, password: bytes, progress: _Progress | None = None) -> None:
    _process(src, dst, password, "decrypt", progress)
