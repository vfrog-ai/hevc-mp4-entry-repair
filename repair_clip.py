#!/usr/bin/env python3
"""repair_clip.py - make an H.265 MP4 clip that switches between sample entries play in Chrome, Edge and Firefox.

The clips are one 'hvc1' video track with two sample entries (two blocks of decoder settings: parameter sets): a few
re-encoded frames use one, the camera's original frames the other, and the track switches between them (stsc). Safari and
ffmpeg follow the switch. The built-in players of Chrome, Edge and Firefox apply the first entry to the whole track and
stop, or show garbage, at the first switch.

What this does to a file, without decoding or re-encoding anything:
  1. in front of every sync sample (keyframe) it writes that sample's own VPS / SPS / PPS (about 90 bytes), when the track
     has more than one sample entry; the sample entries stay as they are. A sample that starts with an access unit
     delimiter keeps the delimiter first and gets the sets right after it;
  2. it corrects twelve bytes in the camera's hvcC header (profile, tier, level), which state "profile 12, level 0" while
     the entry's own SPS says Main, level 5.0. Chrome's Media Source path refuses the uncorrected header;
  3. it rewrites the index for the new sizes and offsets (stsz, co64).
Every video sample keeps its bytes, the frame times do not change. The output is a new file: its size (a few kB more) and
its hash differ from the input's. Running it on a repaired file gives the same file again.

Usage (Python 3.8+, standard library only; reads and writes in 8 MB pieces, so memory stays small):
  python3 repair_clip.py IN.mp4 OUT.mp4            write the repaired copy (IN is never modified)
  python3 repair_clip.py --check IN.mp4            report what the file needs; changes nothing
  python3 repair_clip.py --verify IN.mp4 OUT.mp4   prove OUT holds IN's samples, byte for byte, and the same timing
Each mode prints one JSON line; the exit code is 0 on success, 1 on a failed --verify, 2 on an error.

Layout handled: ordinary (not fragmented) MP4 with one video track, 'hvc1' or 'hev1', 4-byte NAL lengths.
The output is: ftyp, mdat (64-bit size), moov.
"""
import argparse
import hashlib
import json
import os
import shutil
import struct
import sys

PIECE = 8 << 20


def _boxes(b, a=0, e=None):
    e = len(b) if e is None else e
    while a + 8 <= e:
        size, typ = struct.unpack(">I4s", b[a:a + 8]); hdr = 8
        if size == 1:
            size = struct.unpack(">Q", b[a + 8:a + 16])[0]; hdr = 16
        elif size == 0:
            size = e - a
        if size < hdr:
            raise ValueError("broken box at %d" % a)
        yield typ.decode("latin1"), a, a + hdr, a + size
        a += size


def _child(b, name, a, e):
    for typ, s, p, q in _boxes(b, a, e):
        if typ == name:
            return s, p, q
    return None


def _box(typ, payload):
    return struct.pack(">I4s", 8 + len(payload), typ.encode()) + payload


def _full(typ, payload):
    return _box(typ, b"\x00\x00\x00\x00" + payload)


def _top(f, size):
    """[(type, start, payload start, end)] of the file's top-level boxes."""
    o, out = 0, []
    while o + 8 <= size:
        f.seek(o); h = f.read(16); sz, typ = struct.unpack(">I4s", h[:8]); hdr = 8
        if sz == 1:
            sz = struct.unpack(">Q", h[8:16])[0]; hdr = 16
        elif sz == 0:
            sz = size - o
        if sz < hdr:
            raise ValueError("broken top-level box at %d" % o)
        out.append((typ.decode("latin1"), o, o + hdr, o + sz)); o += sz
    return out


def _entry_sets(entry):
    """The VPS / SPS / PPS of a sample entry's hvcC as 4-byte-length-prefixed NAL units: their form inside a sample."""
    for typ, _s, p, q in _boxes(entry, 8 + 78):
        if typ == "hvcC":
            c = entry[p:q]
            if (c[21] & 3) != 3:
                raise ValueError("hvcC: NAL length size %d, not 4 bytes" % ((c[21] & 3) + 1))
            out, o = b"", 23
            for _ in range(c[22]):
                t = c[o] & 0x3F; k = struct.unpack(">H", c[o + 1:o + 3])[0]; o += 3
                for _ in range(k):
                    ln = struct.unpack(">H", c[o:o + 2])[0]
                    if t in (32, 33, 34):
                        out += struct.pack(">I", ln) + c[o + 2:o + 2 + ln]
                    o += 2 + ln
            return out
    raise ValueError("sample entry without hvcC")


def _sps_header(c):
    """hvcC payload -> the twelve header bytes (profile space / tier / profile, compatibility flags, constraint flags,
    level) as its first base-layer SPS states them; None without one."""
    o = 23
    for _ in range(c[22]):
        t = c[o] & 0x3F; k = struct.unpack(">H", c[o + 1:o + 3])[0]; o += 3
        for _ in range(k):
            ln = struct.unpack(">H", c[o:o + 2])[0]; nal = c[o + 2:o + 2 + ln]; o += 2 + ln
            if t == 33 and ln > 15 and (((nal[0] & 1) << 5) | (nal[1] >> 3)) == 0:
                r = bytearray(); z = 0
                for x in nal[2:2 + 48]:                      # the SPS payload without emulation-prevention bytes
                    if z >= 2 and x == 3:
                        z = 0; continue
                    r.append(x); z = z + 1 if x == 0 else 0
                return bytes(r[1:13]) if len(r) >= 13 else None
    return None


class Clip:
    """The index of one MP4: its sample entries and, per sample, file offset, size, sample entry and sync flag."""

    def __init__(self, path):
        self.path = path; self.size = os.path.getsize(path)
        with open(path, "rb") as f:
            top = _top(f, self.size); kinds = [t[0] for t in top]
            if "moof" in kinds:
                raise ValueError("fragmented MP4 is not handled")
            if kinds.count("moov") != 1 or "ftyp" not in kinds:
                raise ValueError("not an MP4 with one moov box (found %s)" % ", ".join(kinds))
            ft = next(t for t in top if t[0] == "ftyp"); mv = next(t for t in top if t[0] == "moov")
            f.seek(ft[1]); self.ftyp = f.read(ft[3] - ft[1]); f.seek(mv[1]); m = self.moov = f.read(mv[3] - mv[1])
        self.moov_payload = mv[2] - mv[1]; self.span = top[-1][3]      # span: where the last top-level box ends
        traks = [x for x in _boxes(m, self.moov_payload, len(m)) if x[0] == "trak"]
        if len(traks) != 1:
            raise ValueError("%d tracks; one video track expected" % len(traks))
        _t, _s, tp, tq = traks[0]; mdia = _child(m, "mdia", tp, tq); minf = _child(m, "minf", mdia[1], mdia[2])
        hdlr = _child(m, "hdlr", mdia[1], mdia[2])
        if hdlr is None or m[hdlr[1] + 8:hdlr[1] + 12] != b"vide":
            raise ValueError("the track is not a video track")
        stbl = _child(m, "stbl", minf[1], minf[2]); sub = lambda n: _child(m, n, stbl[1], stbl[2])
        stsd = sub("stsd"); self.entries = [bytes(m[es:eq]) for _typ, es, _ep, eq in _boxes(m, stsd[1] + 8, stsd[2])]
        for e in self.entries:
            if e[4:8] not in (b"hvc1", b"hev1"):
                raise ValueError("sample entry %r: an H.265 track ('hvc1' / 'hev1') expected" % e[4:8])
        z = sub("stsz"); fixed, n = struct.unpack(">II", m[z[1] + 4:z[1] + 12])
        sizes = [fixed] * n if fixed else list(struct.unpack(">%dI" % n, m[z[1] + 12:z[1] + 12 + 4 * n]))
        c = sub("stsc"); k = struct.unpack(">I", m[c[1] + 4:c[1] + 8])[0]
        rows = [struct.unpack(">III", m[c[1] + 8 + 12 * i:c[1] + 20 + 12 * i]) for i in range(k)]
        co = sub("stco")
        if co:
            k = struct.unpack(">I", m[co[1] + 4:co[1] + 8])[0]; offs = struct.unpack(">%dI" % k, m[co[1] + 8:co[1] + 8 + 4 * k])
        else:
            co = sub("co64"); k = struct.unpack(">I", m[co[1] + 4:co[1] + 8])[0]; offs = struct.unpack(">%dQ" % k, m[co[1] + 8:co[1] + 8 + 8 * k])
        ss = sub("stss")
        if ss:
            k = struct.unpack(">I", m[ss[1] + 4:ss[1] + 8])[0]; self.sync = set(struct.unpack(">%dI" % k, m[ss[1] + 8:ss[1] + 8 + 4 * k]))
        else:
            self.sync = set(range(1, n + 1))
        self.timing = b"".join(bytes(m[x[0]:x[2]]) for x in (sub("stts"), ss, sub("ctts")) if x)       # for --verify
        self.samples, self.chunks = [], []; si = 0; r = 0
        for ci, off in enumerate(offs):
            while r + 1 < len(rows) and rows[r + 1][0] <= ci + 1:
                r += 1
            self.chunks.append(rows[r][1])
            for _ in range(rows[r][1]):
                self.samples.append((off, sizes[si], rows[r][2])); off += sizes[si]; si += 1
        if si != n:
            raise ValueError("the index lists %d samples, the chunks hold %d" % (n, si))
        self.sets = [_entry_sets(e) for e in self.entries]

    def scan(self, f):
        """Per sample (have, at). at: the byte offset inside a sync sample where its entry's parameter sets belong: 0, or
        just after a leading access unit delimiter (NAL type 35), which must stay the first NAL unit. have: the sets are
        already there. Samples that are not sync samples give (False, 0)."""
        out = []
        for i, (off, size, d) in enumerate(self.samples):
            p = self.sets[d - 1]; have = False; at = 0
            if (i + 1) in self.sync and size >= 6:
                f.seek(off); h = f.read(5); ln = int.from_bytes(h[:4], "big")
                if (h[4] >> 1) & 0x3F == 35 and 4 + ln < size:
                    at = 4 + ln
                if p and size >= at + len(p):
                    f.seek(off + at); have = f.read(len(p)) == p
            out.append((have, at))
        return out

    def headers(self):
        """Per sample entry: (the hvcC's twelve header bytes, what its SPS says they should be)."""
        out = []
        for e in self.entries:
            for typ, _s, p, q in _boxes(e, 8 + 78):
                if typ == "hvcC":
                    out.append((bytes(e[p + 1:p + 13]), _sps_header(e[p:q])))
        return out


def correct_header(path):
    """In place, twelve bytes per sample entry at most: the hvcC's profile / tier / level from the entry's own SPS.
    Returns the number of entries corrected."""
    n = 0
    with open(path, "r+b") as f:
        size = f.seek(0, 2)
        for typ, s, p, q in _top(f, size):
            if typ != "moov":
                continue
            f.seek(s); m = f.read(q - s); mp = p - s
            trak = _child(m, "trak", mp, len(m)); mdia = _child(m, "mdia", trak[1], trak[2]); minf = _child(m, "minf", mdia[1], mdia[2])
            stbl = _child(m, "stbl", minf[1], minf[2]); stsd = _child(m, "stsd", stbl[1], stbl[2])
            for _t, es, _ep, eq in _boxes(m, stsd[1] + 8, stsd[2]):
                for kt, _ks, kp, kq in _boxes(m, es + 8 + 78, eq):
                    want = _sps_header(m[kp:kq]) if kt == "hvcC" else None
                    if want and m[kp + 1:kp + 13] != want:
                        f.seek(s + kp + 1); f.write(want); n += 1
    return n


def _copy(src, dst, a, b):
    src.seek(a); left = b - a
    while left > 0:
        buf = src.read(min(PIECE, left))
        if not buf:
            raise IOError("unexpected end of the input file")
        dst.write(buf); left -= len(buf)


def repair(src, dst):
    if os.path.exists(dst) and os.path.samefile(src, dst):
        raise ValueError("IN and OUT are the same file; the input is never modified")
    c = Clip(src); tmp = "%s.tmp%d" % (dst, os.getpid())
    try:
        return _repair(c, src, dst, tmp)
    except BaseException:
        if os.path.exists(tmp):                                 # never leave a partial file behind
            os.remove(tmp)
        raise


def _repair(c, src, dst, tmp):
    n = len(c.samples)
    with open(src, "rb") as f:
        scan = c.scan(f)
        add = [c.sets[d - 1] if (i + 1) in c.sync and not scan[i][0] else b"" for i, (_o, _z, d) in enumerate(c.samples)]
        if len(c.entries) < 2 or not any(add):                  # nothing to insert: a copy, and the header bytes
            shutil.copyfile(src, tmp); fixed = correct_header(tmp); os.replace(tmp, dst)
            return {"samples": n, "sample_entries": len(c.entries), "sets_added": 0, "header_corrected": fixed,
                    "size_in": c.size, "size_out": os.path.getsize(dst)}
        sizes = [len(a) + z for a, (_o, z, _d) in zip(add, c.samples)]
        offs, o, si = [], len(c.ftyp) + 16, 0
        for k in c.chunks:
            offs.append(o); o += sum(sizes[si:si + k]); si += k
        stsz = _full("stsz", struct.pack(">II", 0, n) + struct.pack(">%dI" % n, *sizes))
        co64 = _full("co64", struct.pack(">I", len(offs)) + struct.pack(">%dQ" % len(offs), *offs))
        m = c.moov

        def rebuild(a, e):
            out = b""
            for typ, s, p, q in _boxes(m, a, e):
                if typ in ("trak", "mdia", "minf", "stbl"):
                    out += _box(typ, rebuild(p, q))
                elif typ == "stsz":
                    out += stsz
                elif typ in ("stco", "co64"):
                    out += co64
                else:
                    out += m[s:q]
            return out
        moov = _box("moov", rebuild(c.moov_payload, len(m)))
        with open(tmp, "wb") as g:
            g.write(c.ftyp); g.write(struct.pack(">I4sQ", 1, b"mdat", 16 + sum(sizes)))
            a = b = None                                          # the run of input bytes [a, b) waiting to be copied
            for pre, (_have, at), (off, size, _d) in zip(add, scan, c.samples):
                if off != b:                                      # not adjacent in the input: write the run, start a new one
                    if a is not None and b > a:
                        _copy(f, g, a, b)
                    a = b = off
                if pre:                                           # the run up to the insert point, then the sets
                    b = off + at
                    if b > a:
                        _copy(f, g, a, b)
                    g.write(pre); a = b
                b = off + size
            if a is not None and b > a:
                _copy(f, g, a, b)
            g.write(moov)
    fixed = correct_header(tmp); os.replace(tmp, dst)
    return {"samples": n, "sample_entries": len(c.entries), "sets_added": sum(1 for a in add if a), "header_corrected": fixed,
            "size_in": c.size, "size_out": os.path.getsize(dst)}


def check(path):
    c = Clip(path)
    with open(path, "rb") as f:
        scan = c.scan(f)
    wrong = sum(1 for got, want in c.headers() if want and got != want)
    missing = sum(1 for i, (_o, _z, d) in enumerate(c.samples) if (i + 1) in c.sync and c.sets[d - 1] and not scan[i][0]) if len(c.entries) > 1 else 0
    switches = sum(1 for i in range(1, len(c.samples)) if c.samples[i][2] != c.samples[i - 1][2])
    return {"samples": len(c.samples), "sync_samples": len(c.sync), "sample_entries": len(c.entries), "switches": switches,
            "sync_samples_without_sets": missing, "headers_wrong": wrong, "needs_repair": bool(missing or wrong), "size": c.size}


def verify(src, dst):
    a, b = Clip(src), Clip(dst); bad = []
    if len(a.samples) != len(b.samples):
        bad.append("%d samples in, %d out" % (len(a.samples), len(b.samples)))
    if a.timing != b.timing or a.sync != b.sync:
        bad.append("the timing or sync tables differ")
    if [x[2] for x in a.samples] != [x[2] for x in b.samples] or a.sets != b.sets:
        bad.append("sample entries or their parameter sets differ")
    if any(want and got != want for got, want in b.headers()):
        bad.append("an hvcC header disagrees with its SPS")
    if b.span != b.size:
        bad.append("the output's top-level boxes end at byte %d, the file has %d" % (b.span, b.size))
    if any(o + z > b.size for o, z, _d in b.samples):
        bad.append("the output's index points past the end of the file")
    h1, h2 = hashlib.sha256(), hashlib.sha256()
    if not bad:
        with open(src, "rb") as f, open(dst, "rb") as g:
            s1, s2 = a.scan(f), b.scan(g)
            if len(b.entries) > 1 and not all(s2[i][0] for i, (_o, _z, d) in enumerate(b.samples) if (i + 1) in b.sync and b.sets[d - 1]):
                bad.append("a sync sample has no parameter sets in front of it")
            for i, ((o1, z1, d), (o2, z2, _d)) in enumerate(zip(a.samples, b.samples)):
                if bad:
                    break
                skip = len(b.sets[d - 1]) if s2[i][0] and not s1[i][0] else 0     # sets the repair put in
                if z2 - skip != z1:
                    bad.append("sample %d: %d bytes in, %d out" % (i + 1, z1, z2 - skip)); break
                f.seek(o1); x = f.read(z1); g.seek(o2); y = g.read(z2)
                if skip:
                    y = y[:s2[i][1]] + y[s2[i][1] + skip:]
                h1.update(x); h2.update(y)
        if not bad and h1.digest() != h2.digest():
            bad.append("the samples' bytes differ")
    return {"ok": not bad, "samples": len(a.samples), "problems": bad, "samples_sha256": h1.hexdigest() if not bad else None}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report what IN needs; change nothing")
    ap.add_argument("--verify", action="store_true", help="prove OUT holds IN's samples byte for byte")
    ap.add_argument("files", nargs="+", metavar="FILE", help="IN.mp4 [OUT.mp4]")
    a = ap.parse_args()
    try:
        if a.check:
            if len(a.files) != 1:
                ap.error("--check takes one file")
            res = check(a.files[0])
        elif len(a.files) != 2:
            ap.error("IN.mp4 and OUT.mp4 are needed")
        elif a.verify:
            res = verify(a.files[0], a.files[1])
        else:
            res = repair(a.files[0], a.files[1])
    except Exception as e:                                       # a damaged or unsupported file, or an I/O failure
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, e), "file": a.files[0]})); return 2
    print(json.dumps(res)); return 1 if a.verify and not res["ok"] else 0


if __name__ == "__main__":
    sys.exit(main())
