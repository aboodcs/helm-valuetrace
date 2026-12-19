"""Strict non-ZIP64 report ZIP profile, preflighted before bounded decompression.

No archive-controlled filesystem paths are ever opened or extracted. Central and
local headers, data descriptors, CRC and exact deflate consumption are validated.
"""

import stat
import struct
import unicodedata
import zlib

from .errors import check

_END = struct.Struct("<4s4H2IH")
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")


def _read(stream, count):
    data = stream.read(count)
    check(len(data) == count, "INVALID_ARCHIVE")
    return data


def validate_archive(stream, length, request, limits, tick):
    check(length >= _END.size, "INVALID_ARCHIVE")
    stream.seek(length - _END.size)
    end = _END.unpack(_read(stream, _END.size))
    signature, disk, start_disk, on_disk, entries, size, offset, comment = end
    check(
        signature == b"PK\x05\x06"
        and disk == start_disk == comment == 0
        and 0 < entries == on_disk <= limits.max_entries
        and size <= limits.max_central_directory_bytes
        and offset + size == length - _END.size,
        "INVALID_ARCHIVE",
    )
    check(entries != 0xFFFF and size != 0xFFFFFFFF and offset != 0xFFFFFFFF, "INVALID_ARCHIVE")
    stream.seek(offset)
    directory = _read(stream, size)
    position, declared_total, names, records = 0, 0, set(), []
    allowlist = {request.report_member}
    if request.markdown_member is not None:
        allowlist.add(request.markdown_member)
    for _ in range(entries):
        tick()
        check(position + _CENTRAL.size <= size, "INVALID_ARCHIVE")
        row = _CENTRAL.unpack_from(directory, position)
        (
            sig,
            _made,
            version,
            flags,
            method,
            _time,
            _date,
            crc,
            compressed,
            expanded,
            nlen,
            extra,
            note,
            disk,
            _attr,
            external,
            local,
        ) = row
        check(
            sig == b"PK\x01\x02"
            and version <= 20
            and disk == extra == note == 0
            and method in (0, 8)
            and not flags & ~(0x800 | 8 | 6)
            and not (method == 0 and flags & 6)
            and 0 < nlen <= 512
            and position + _CENTRAL.size + nlen <= size,
            "INVALID_ARCHIVE",
        )
        raw_name = directory[position + _CENTRAL.size : position + _CENTRAL.size + nlen]
        name = raw_name.decode("utf-8" if flags & 0x800 else "ascii")
        normalized = unicodedata.normalize("NFC", name).casefold()
        check(normalized not in names, "INVALID_ARCHIVE")
        names.add(normalized)
        check(name in allowlist, "INVALID_ARCHIVE")
        mode = external >> 16
        check(stat.S_IFMT(mode) in (0, stat.S_IFREG) and not external & 0x58, "INVALID_ARCHIVE")
        check(
            0 < expanded <= limits.max_entry_bytes
            and compressed <= length
            and expanded <= max(1, compressed) * limits.max_ratio,
            "RESOURCE_LIMIT",
        )
        declared_total += expanded
        check(declared_total <= limits.max_uncompressed_bytes, "RESOURCE_LIMIT")
        records.append((name, raw_name, version, flags, method, crc, compressed, expanded, local))
        position += _CENTRAL.size + nlen
    check(
        position == size and request.report_member in {row[0] for row in records}, "INVALID_ARCHIVE"
    )
    cursor, actual_total, result = 0, 0, {}
    for name, raw_name, version, flags, method, crc, compressed, expanded, local in records:
        tick()
        check(local == cursor and local + _LOCAL.size <= offset, "INVALID_ARCHIVE")
        stream.seek(local)
        row = _LOCAL.unpack(_read(stream, _LOCAL.size))
        sig, lv, lf, lm, _time, _date, lc, ls, lu, nlen, extra = row
        check(
            sig == b"PK\x03\x04"
            and (lv, lf, lm) == (version, flags, method)
            and nlen == len(raw_name)
            and extra == 0
            and (lc, ls, lu) in ((0, 0, 0), (crc, compressed, expanded))
            and (flags & 8 or (lc, ls, lu) == (crc, compressed, expanded)),
            "INVALID_ARCHIVE",
        )
        check(_read(stream, nlen) == raw_name, "INVALID_ARCHIVE")
        check(stream.tell() + compressed <= offset, "INVALID_ARCHIVE")
        left, actual, checksum, chunks = compressed, 0, 0, []
        inflater = zlib.decompressobj(-15) if method == 8 else None
        while left:
            tick()
            block = _read(stream, min(left, limits.chunk_bytes))
            left -= len(block)
            while block:
                tick()
                if inflater is not None:
                    out = inflater.decompress(block, min(limits.chunk_bytes, expanded - actual + 1))
                    check(not inflater.unused_data, "INVALID_ARCHIVE")
                    tail = inflater.unconsumed_tail
                    check(out or len(tail) < len(block), "INVALID_ARCHIVE")
                    block = tail
                else:
                    out, block = block, b""
                actual += len(out)
                actual_total += len(out)
                check(
                    actual <= expanded
                    and actual <= limits.max_entry_bytes
                    and actual_total <= limits.max_uncompressed_bytes,
                    "RESOURCE_LIMIT",
                )
                chunks.append(out)
                checksum = zlib.crc32(out, checksum)
        check(inflater is None or inflater.eof, "INVALID_ARCHIVE")
        check(actual == expanded and checksum == crc, "INVALID_ARCHIVE")
        if flags & 8:
            descriptor = _read(stream, 4)
            if descriptor == b"PK\x07\x08":
                descriptor = _read(stream, 4)
            check(struct.unpack("<I", descriptor)[0] == crc, "INVALID_ARCHIVE")
            check(
                struct.unpack("<II", _read(stream, 8)) == (compressed, expanded), "INVALID_ARCHIVE"
            )
        cursor = stream.tell()
        check(cursor <= offset, "INVALID_ARCHIVE")
        payload = b"".join(chunks)
        check(not payload.startswith((b"PK\x03\x04", b"PK\x05\x06")), "INVALID_ARCHIVE")
        result[name] = payload
    check(cursor == offset and actual_total == declared_total, "INVALID_ARCHIVE")
    return result, actual_total
