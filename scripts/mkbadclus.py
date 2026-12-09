#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Record bad clusters in $BadClus:$Bad of a freshly made NTFS image.

usage: mkbadclus.py IMAGE N [--mark-used]
Puts N single-cluster bad runs, each in a different $Bitmap page
(PAGE_SIZE * 8 = 32768 clusters per page), in the free last quarter of the
volume. With --mark-used the clusters are also set in $Bitmap, so the
volume is consistent; otherwise the first rw mount repairs $Bitmap.
"""
import struct
import sys

img_path, n = sys.argv[1], int(sys.argv[2])
mark_used = "--mark-used" in sys.argv[3:]
f = open(img_path, "r+b")

boot = f.read(512)
bps = struct.unpack_from("<H", boot, 0x0B)[0]
spc = boot[0x0D]
total_sectors = struct.unpack_from("<Q", boot, 0x28)[0]
mft_lcn = struct.unpack_from("<Q", boot, 0x30)[0]
mftmirr_lcn = struct.unpack_from("<Q", boot, 0x38)[0]
cpr = struct.unpack_from("<b", boot, 0x40)[0]
csize = bps * spc
rec_size = (1 << -cpr) if cpr < 0 else cpr * csize
nr_clusters = total_sectors // spc


def rec_off(no):
    return mft_lcn * csize + no * rec_size


def read_rec(no):
    f.seek(rec_off(no))
    r = bytearray(f.read(rec_size))
    assert r[:4] == b"FILE", "bad record magic"
    usa_ofs, usa_cnt = struct.unpack_from("<HH", r, 4)
    usn = r[usa_ofs:usa_ofs + 2]
    for i in range(1, usa_cnt):
        end = i * bps - 2
        assert r[end:end + 2] == usn, "torn record"
        r[end:end + 2] = r[usa_ofs + 2 * i:usa_ofs + 2 * i + 2]
    return r


def write_rec(no, r):
    usa_ofs, usa_cnt = struct.unpack_from("<HH", r, 4)
    usn = (struct.unpack_from("<H", r, usa_ofs)[0] + 1) & 0xFFFF or 1
    struct.pack_into("<H", r, usa_ofs, usn)
    for i in range(1, usa_cnt):
        end = i * bps - 2
        r[usa_ofs + 2 * i:usa_ofs + 2 * i + 2] = r[end:end + 2]
        struct.pack_into("<H", r, end, usn)
    f.seek(rec_off(no))
    f.write(r)


def attrs(r):
    off = struct.unpack_from("<H", r, 0x14)[0]
    while True:
        t, ln = struct.unpack_from("<II", r, off)
        if t == 0xFFFFFFFF:
            return
        nl, no = r[off + 9], struct.unpack_from("<H", r, off + 10)[0]
        name = r[off + no:off + no + 2 * nl].decode("utf-16le")
        yield off, t, ln, name
        off += ln


def sbytes(v):
    for k in range(1, 9):
        if -(1 << (8 * k - 1)) <= v < (1 << (8 * k - 1)):
            return k
    raise ValueError(v)


def encode(runs):
    out, prev = bytearray(), 0
    for length, lcn in runs:
        lb = sbytes(length)
        if lcn is None:
            out.append(lb)
            out += length.to_bytes(lb, "little", signed=True)
        else:
            d = lcn - prev
            ob = sbytes(d)
            out.append((ob << 4) | lb)
            out += length.to_bytes(lb, "little", signed=True)
            out += d.to_bytes(ob, "little", signed=True)
            prev = lcn
    out.append(0)
    return out


def decode(mp):
    runs, i, lcn = [], 0, 0
    while mp[i]:
        lb, ob = mp[i] & 0xF, mp[i] >> 4
        i += 1
        length = int.from_bytes(mp[i:i + lb], "little", signed=True)
        i += lb
        if ob:
            lcn += int.from_bytes(mp[i:i + ob], "little", signed=True)
            runs.append((length, lcn))
        else:
            runs.append((length, None))
        i += ob
    return runs


BITS_PER_PAGE = 4096 * 8
first_page = nr_clusters * 3 // 4 // BITS_PER_PAGE + 1
bad = []
for k in range(n):
    lcn = (first_page + 2 * k) * BITS_PER_PAGE + 123
    assert lcn < nr_clusters - 1
    assert abs(lcn - mftmirr_lcn) > 64
    bad.append(lcn)

# $Bitmap (record 6): check the clusters are free, optionally mark them used.
r6 = read_rec(6)
bm_runs = None
for off, t, ln, name in attrs(r6):
    if t == 0x80 and name == "" and r6[off + 8]:
        mpo = struct.unpack_from("<H", r6, off + 0x20)[0]
        bm_runs = decode(r6[off + mpo:off + ln])
assert bm_runs, "no non-resident $Bitmap data"


def bm_byte_pos(lcn):
    byte = lcn // 8
    vcn = byte // csize
    for length, rl_lcn in bm_runs:
        if vcn < length:
            return (rl_lcn + vcn) * csize + byte % csize
        vcn -= length
    raise ValueError(lcn)


for lcn in bad:
    p = bm_byte_pos(lcn)
    f.seek(p)
    b = f.read(1)[0]
    assert not b & (1 << (lcn % 8)), f"cluster {lcn} already in use"
    if mark_used:
        f.seek(p)
        f.write(bytes([b | (1 << (lcn % 8))]))

# $BadClus (record 8): rewrite the $Bad runlist.
r8 = read_rec(8)
for off, t, ln, name in attrs(r8):
    if t == 0x80 and name == "$Bad":
        break
else:
    raise SystemExit("no $Bad stream")
assert r8[off + 8], "$Bad is resident"
mpo = struct.unpack_from("<H", r8, off + 0x20)[0]
old_runs = decode(r8[off + mpo:off + ln])
assert old_runs == [(nr_clusters, None)], f"$Bad not empty: {old_runs}"

runs, vcn = [], 0
for lcn in bad:
    runs.append((lcn - vcn, None))
    runs.append((1, lcn))
    vcn = lcn + 1
runs.append((nr_clusters - vcn, None))
mp = encode(runs)
new_ln = (mpo + len(mp) + 7) & ~7
delta = new_ln - ln
in_use, alloc = struct.unpack_from("<II", r8, 0x18)
assert in_use + delta <= alloc, "no room in $BadClus record"
tail = bytes(r8[off + ln:in_use])
r8[off + mpo:off + new_ln] = mp + bytes(new_ln - mpo - len(mp))
r8[off + new_ln:off + new_ln + len(tail)] = tail
struct.pack_into("<I", r8, off + 4, new_ln)
struct.pack_into("<I", r8, 0x18, in_use + delta)
del r8[rec_size:]
r8 += bytes(rec_size - len(r8))
write_rec(8, r8)
f.close()
print(f"nr_clusters={nr_clusters} cluster={csize} bad={bad} "
      f"bitmap_pages={[l // BITS_PER_PAGE for l in bad]} mark_used={mark_used}")
