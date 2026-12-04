"""Read the FairPlay cryptid of a Mach-O binary (thin or fat) without external tools.

cryptid > 0  -> the __TEXT segment is still FairPlay-encrypted (App Store download)
cryptid == 0 -> decrypted (or never encrypted, e.g. ad-hoc / enterprise build)
None         -> not a Mach-O file we understand
"""
from __future__ import annotations

import struct

_MH_MAGIC = 0xFEEDFACE        # 32-bit, little-endian on disk
_MH_MAGIC_64 = 0xFEEDFACF     # 64-bit, little-endian on disk
_FAT_MAGIC = 0xCAFEBABE       # fat header is big-endian
_FAT_MAGIC_64 = 0xCAFEBABF
_LC_ENCRYPTION_INFO = 0x21
_LC_ENCRYPTION_INFO_64 = 0x2C


def _thin_cryptid(f, base: int) -> int | None:
    f.seek(base)
    head = f.read(32)
    if len(head) < 28:
        return None
    magic = struct.unpack_from("<I", head, 0)[0]
    if magic == _MH_MAGIC_64:
        header_size = 32
    elif magic == _MH_MAGIC:
        header_size = 28
    else:
        return None
    ncmds, sizeofcmds = struct.unpack_from("<II", head, 16)
    f.seek(base + header_size)
    cmds = f.read(sizeofcmds)
    p = 0
    for _ in range(ncmds):
        if p + 8 > len(cmds):
            break
        cmd, cmdsize = struct.unpack_from("<II", cmds, p)
        if cmd in (_LC_ENCRYPTION_INFO, _LC_ENCRYPTION_INFO_64) and p + 20 <= len(cmds):
            _cryptoff, _cryptsize, cryptid = struct.unpack_from("<III", cmds, p + 8)
            return cryptid
        if cmdsize <= 0:
            break
        p += cmdsize
    return 0  # Mach-O without an encryption load command => not encrypted


def cryptid_of_fileobj(f) -> int | None:
    """f must be a seekable binary file object positioned anywhere."""
    f.seek(0)
    head = f.read(8)
    if len(head) < 8:
        return None
    magic_be = struct.unpack_from(">I", head, 0)[0]
    if magic_be in (_FAT_MAGIC, _FAT_MAGIC_64):
        nfat = struct.unpack_from(">I", head, 4)[0]
        entry = 20 if magic_be == _FAT_MAGIC else 32
        f.seek(8)
        table = f.read(nfat * entry)
        ids = []
        for i in range(nfat):
            if magic_be == _FAT_MAGIC:
                _cpu, _sub, offset, _size, _align = struct.unpack_from(">IIIII", table, i * entry)
            else:
                _cpu, _sub, offset, _size, _align, _res = struct.unpack_from(">IIQQII", table, i * entry)
            cid = _thin_cryptid(f, offset)
            if cid is not None:
                ids.append(cid)
        return max(ids) if ids else None
    return _thin_cryptid(f, 0)


def cryptid_of_file(path: str) -> int | None:
    with open(path, "rb") as f:
        return cryptid_of_fileobj(f)
