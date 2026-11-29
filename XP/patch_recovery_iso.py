#!/usr/bin/env python3
"""
patch_recovery_iso.py — unlock Sony VAIO PCG-SRX7 recovery CDs.

Takes an ORIGINAL recovery disc image and produces a patched image that bypasses
Sony's model checks, without shipping any Sony binaries: the patches are applied
to the files that already exist in the user's own image.

Two disc types are auto-detected:

  * System Recovery CD1  (/SONY/INSTALL4.EXE present)
      - INSTALL4.EXE  @0x243c  74 -> EB      (boot-time model screen; JZ -> JMP)
      - RECOVERY.EXE  @0x14b0  81EC40020000 -> B8 01 00 00 00 C3  (VSRU model gate)
      - RESTORER.EXE  replaced with the lock-free build (so a cross-model OS
        restore completes past the msg-150 image lock); zero-padded to the
        original file size so the ISO layout — and the El Torito boot — stay intact.
    All three are written directly at the files' ISO extents: size-neutral, no
    re-authoring, everything else byte-for-byte unchanged.

  * Application Restore CD  (/SONY.PAC + /AUTORUN.INF, no binaries on the disc)
      Rebuilt with APPRUN.EXE added and AUTORUN.INF rewritten to OPEN=APPRUN.EXE.
      APPRUN runs the in-place patcher on C:\\...\\InstExec.exe + bin\\kcap.exe at
      application-restore time (it carries those byte patches itself). SONY.PAC is
      copied verbatim.

Image formats handled for BOTH input and output (auto-matched):
  * 2048-byte ISO9660 (.iso)         — direct byte writes
  * raw Mode-1/2352 dump (.bin/.iso) — touched sectors get fresh EDC + ECC

Requires: pycdlib  (pip install pycdlib)
Bundled: RESTORER.EXE + APPRUN.EXE sit next to this script.

Docs (in the repo): source/restorer/APPLICATION_RECOVERY_UNLOCK.md,
source/restorer/XP_MODEL_LOCK_ANALYSIS.md
"""
import argparse
import io
import os
import sys
import tempfile

try:
    import pycdlib
except ImportError:
    sys.exit("error: pycdlib is required — install with:  pip install pycdlib")

# --------------------------------------------------------------------------- #
#  CD-ROM Mode-1 EDC/ECC codec (ECMA-130), after Neill Corlett's eccedc.
#  Verified to reproduce real discs byte-for-byte.
# --------------------------------------------------------------------------- #
_EDC = [0] * 256
_ECC_F = [0] * 256
_ECC_B = [0] * 256
for _i in range(256):
    _j = (_i << 1) ^ (0x11D if (_i & 0x80) else 0)
    _ECC_F[_i] = _j & 0xFF
    _ECC_B[(_i ^ (_j & 0xFF)) & 0xFF] = _i
    _e = _i
    for _ in range(8):
        _e = (_e >> 1) ^ (0xD8018001 if (_e & 1) else 0)
    _EDC[_i] = _e & 0xFFFFFFFF
_SYNC = bytes([0x00] + [0xFF] * 10 + [0x00])


def _edc(data, start, size):
    e = 0
    for k in range(start, start + size):
        e = (e >> 8) ^ _EDC[(e ^ data[k]) & 0xFF]
    return e & 0xFFFFFFFF


def _ecc_block(sec, major_count, minor_count, major_mult, minor_inc, dstoff):
    size = major_count * minor_count
    base = 0x0C
    for major in range(major_count):
        index = (major >> 1) * major_mult + (major & 1)
        a = b = 0
        for _ in range(minor_count):
            t = sec[base + index]
            index += minor_inc
            if index >= size:
                index -= size
            a ^= t
            b ^= t
            a = _ECC_F[a]
        a = _ECC_B[(_ECC_F[a] ^ b) & 0xFF]
        sec[dstoff + major] = a
        sec[dstoff + major + major_count] = (a ^ b) & 0xFF


def _lba_msf(lba):
    f = lba + 150
    m, r = divmod(f, 75 * 60)
    s, fr = divmod(r, 75)
    bcd = lambda n: ((n // 10) << 4) | (n % 10)
    return bcd(m), bcd(s), bcd(fr)


def encode_mode1(data2048, lba):
    """Build one 2352-byte Mode-1 sector from 2048 data bytes at the given LBA."""
    sec = bytearray(2352)
    sec[0:12] = _SYNC
    m, s, fr = _lba_msf(lba)
    sec[12], sec[13], sec[14], sec[15] = m, s, fr, 0x01
    sec[16:16 + 2048] = data2048
    e = _edc(sec, 0x00, 0x810)
    sec[0x810] = e & 0xFF
    sec[0x811] = (e >> 8) & 0xFF
    sec[0x812] = (e >> 16) & 0xFF
    sec[0x813] = (e >> 24) & 0xFF
    _ecc_block(sec, 86, 24, 2, 86, 0x81C)
    _ecc_block(sec, 52, 43, 86, 88, 0x81C + 0xAC)
    return bytes(sec)


# --------------------------------------------------------------------------- #
#  Image-format handling
# --------------------------------------------------------------------------- #
FMT_2048 = "2048"
FMT_2352 = "2352"


def detect_format(path):
    with open(path, "rb") as f:
        head = f.read(0x9320)
    if head[:12] == _SYNC and head[0x9311:0x9316] == b"CD001":
        return FMT_2352
    if head[0x8001:0x8006] == b"CD001":
        return FMT_2048
    raise ValueError("unrecognized image: not a 2048-byte ISO9660 or raw Mode-1/2352 dump")


def strip_2352(path):
    """Read a 2352 image, return its 2048-byte user-data stream."""
    size = os.path.getsize(path)
    nsec = size // 2352
    out = bytearray(nsec * 2048)
    with open(path, "rb") as f:
        for i in range(nsec):
            sec = f.read(2352)
            out[i * 2048:(i + 1) * 2048] = sec[16:16 + 2048]
    return out


def read_2048(path, fmt):
    if fmt == FMT_2048:
        return bytearray(open(path, "rb").read())
    return strip_2352(path)


# --------------------------------------------------------------------------- #
#  pycdlib helpers
# --------------------------------------------------------------------------- #
def _open_iso(data2048):
    """Open an in-memory 2048 ISO with pycdlib (from a temp file)."""
    tf = tempfile.NamedTemporaryFile(suffix=".iso", delete=False)
    tf.write(data2048)
    tf.close()
    iso = pycdlib.PyCdlib()
    iso.open(tf.name)
    return iso, tf.name


def _record_extent_size(iso, iso_path):
    rec = iso.get_record(iso_path=iso_path)
    lba = rec.extent_location()
    size = rec.get_data_length() if hasattr(rec, "get_data_length") else rec.data_length
    return lba, size


def _read_file(iso, iso_path):
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(buf, iso_path=iso_path)
    return buf.getvalue()


def _has(iso, iso_path):
    try:
        iso.get_record(iso_path=iso_path)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
#  Patch definitions
# --------------------------------------------------------------------------- #
INSTALL4 = "/SONY/INSTALL4.EXE;1"
RECOVERY = "/SONY/VSRU/RECOVERY.EXE;1"
RESTORER = "/SONY/RESTORER.EXE;1"
APPCD_FILES = ("/SONY.PAC;1", "/AUTORUN.INF;1")

# (file offset, expected original bytes, replacement bytes)
BYTE_PATCHES = {
    INSTALL4: [(0x243C, b"\x74", b"\xEB")],                           # JZ -> JMP
    RECOVERY: [(0x14B0, b"\x81\xEC\x40\x02\x00\x00", b"\xB8\x01\x00\x00\x00\xC3")],
}

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RESTORER = os.path.join(HERE, "RESTORER.EXE")
DEFAULT_APPRUN = os.path.join(HERE, "APPRUN.EXE")
AUTORUN_INF = b"[autorun]\r\nOPEN=APPRUN.EXE\r\n"


def _apply_bytes(data2048, abs_off, expect, repl, label, changed):
    cur = bytes(data2048[abs_off:abs_off + len(expect)])
    if cur == repl:
        print(f"    {label}: already patched — skipping")
        return
    if cur != expect:
        raise SystemExit(
            f"error: {label}: unexpected bytes {cur.hex()} (expected {expect.hex()}). "
            "This image is a different build than the tool targets."
        )
    data2048[abs_off:abs_off + len(repl)] = repl
    for lba in range(abs_off // 2048, (abs_off + len(repl) - 1) // 2048 + 1):
        changed.add(lba)
    print(f"    {label}: patched {expect.hex()} -> {repl.hex()}")


# --------------------------------------------------------------------------- #
#  Disc 1 — System Recovery CD1
# --------------------------------------------------------------------------- #
def patch_cd1(data2048, iso, restorer_path, do_recovery, do_restorer):
    changed = set()
    # byte patches
    targets = [INSTALL4]
    if do_recovery:
        targets.append(RECOVERY)
    for p in targets:
        lba, size = _record_extent_size(iso, p)
        base = lba * 2048
        for off, expect, repl in BYTE_PATCHES[p]:
            _apply_bytes(data2048, base + off, expect, repl,
                         f"{p.split('/')[-1].split(';')[0]} @0x{off:x}", changed)
    # restorer replacement (zero-padded to the original file size, in place)
    if do_restorer:
        lba, size = _record_extent_size(iso, RESTORER)
        new = open(restorer_path, "rb").read()
        if len(new) > size:
            raise SystemExit(
                f"error: replacement RESTORER.EXE ({len(new)} B) is larger than the "
                f"original slot ({size} B); cannot patch in place."
            )
        padded = new + b"\x00" * (size - len(new))
        base = lba * 2048
        data2048[base:base + size] = padded
        nsec = (size + 2047) // 2048
        for s in range(nsec):
            changed.add(lba + s)
        print(f"    RESTORER.EXE: replaced with lock-free build "
              f"({len(new)} B, padded to {size} B, {nsec} sectors)")
    return changed


# --------------------------------------------------------------------------- #
#  Application Restore CD — rebuild with APPRUN
# --------------------------------------------------------------------------- #
def build_appcd(src_iso, apprun_path):
    """Return a fresh 2048 ISO (bytes): APPRUN.EXE + AUTORUN.INF + verbatim SONY.PAC."""
    # pull SONY.PAC out of the source to a temp file (602 MB)
    pac = tempfile.NamedTemporaryFile(suffix=".pac", delete=False)
    with open(pac.name, "wb") as f:
        src_iso.get_file_from_iso_fp(f, iso_path="/SONY.PAC;1")
    pac.close()
    apprun = open(apprun_path, "rb").read()

    out = pycdlib.PyCdlib()
    out.new(interchange_level=1, joliet=3, vol_ident="RECOVERYCD", sys_ident="")
    out.add_fp(io.BytesIO(apprun), len(apprun), "/APPRUN.EXE;1", joliet_path="/APPRUN.EXE")
    out.add_fp(io.BytesIO(AUTORUN_INF), len(AUTORUN_INF), "/AUTORUN.INF;1",
               joliet_path="/AUTORUN.INF")
    pac_sz = os.path.getsize(pac.name)
    with open(pac.name, "rb") as pf:
        out.add_fp(pf, pac_sz, "/SONY.PAC;1", joliet_path="/SONY.PAC")
        tf = tempfile.NamedTemporaryFile(suffix=".iso", delete=False)
        tf.close()
        out.write(tf.name)
    out.close()
    data = bytearray(open(tf.name, "rb").read())
    os.unlink(pac.name)
    os.unlink(tf.name)
    return data


# --------------------------------------------------------------------------- #
#  Output writer (format-matched)
# --------------------------------------------------------------------------- #
def write_output(out_path, data2048, fmt_out, src_path, src_fmt, changed):
    if fmt_out == FMT_2048:
        with open(out_path, "wb") as f:
            f.write(data2048)
        return
    # 2352 output
    nsec = len(data2048) // 2048
    if changed is None:
        # full re-encode (rebuilt image, e.g. app CD)
        with open(out_path, "wb") as f:
            for i in range(nsec):
                f.write(encode_mode1(data2048[i * 2048:(i + 1) * 2048], i))
                if i % 20000 == 0:
                    print(f"    encoding 2352 … {i}/{nsec} sectors", end="\r")
        print(" " * 60, end="\r")
    else:
        # in-place: copy original raw, re-encode only changed sectors
        if src_fmt != FMT_2352:
            # original was 2048 but 2352 output requested: full encode
            write_output(out_path, data2048, fmt_out, src_path, src_fmt, None)
            return
        import shutil
        shutil.copyfile(src_path, out_path)
        with open(out_path, "r+b") as f:
            for lba in sorted(changed):
                f.seek(lba * 2352)
                f.write(encode_mode1(data2048[lba * 2048:(lba + 1) * 2048], lba))


# --------------------------------------------------------------------------- #
#  Verification
# --------------------------------------------------------------------------- #
def verify(out_path):
    fmt = detect_format(out_path)
    data = read_2048(out_path, fmt)
    iso, tmp = _open_iso(data)
    try:
        if _has(iso, INSTALL4):
            kind = "System Recovery CD1"
            d = _read_file(iso, INSTALL4)
            ok_i = d[0x243C] == 0xEB
            checks = [f"INSTALL4 @0x243c = {d[0x243C]:02x} ({'ok' if ok_i else 'NOT PATCHED'})"]
            if _has(iso, RECOVERY):
                r = _read_file(iso, RECOVERY)
                ok_r = r[0x14B0:0x14B6] == b"\xB8\x01\x00\x00\x00\xC3"
                checks.append(f"RECOVERY @0x14b0 = {r[0x14B0:0x14B6].hex()} ({'ok' if ok_r else 'unpatched'})")
            rb = _read_file(iso, RESTORER)
            is_mz = rb[:2] == b"MZ"
            checks.append(f"RESTORER.EXE {len(rb)} B, MZ={is_mz}")
        else:
            kind = "Application Restore CD"
            names = [f.split("/")[-1] for _, _, fl in iso.walk(iso_path="/") for f in fl]
            ar = _read_file(iso, "/AUTORUN.INF;1")
            checks = [f"files: {sorted(names)}",
                      f"AUTORUN.INF = {ar!r}"]
        print(f"  verify [{kind}] ({fmt}):")
        for c in checks:
            print(f"    {c}")
    finally:
        iso.close()
        os.unlink(tmp)


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Patch a Sony PCG-SRX7 recovery CD image.")
    ap.add_argument("input", help="original recovery disc image (.iso/.bin, 2048 or 2352)")
    ap.add_argument("output", help="patched image to write")
    ap.add_argument("--format", choices=["auto", FMT_2048, FMT_2352], default="auto",
                    help="output format (default: match input)")
    ap.add_argument("--restorer", default=DEFAULT_RESTORER, help="lock-free RESTORER.EXE")
    ap.add_argument("--apprun", default=DEFAULT_APPRUN, help="APPRUN.EXE launcher")
    ap.add_argument("--no-recovery", action="store_true", help="skip the recovery.exe patch (CD1)")
    ap.add_argument("--no-restorer", action="store_true", help="skip the RESTORER.EXE swap (CD1)")
    args = ap.parse_args()

    fmt_in = detect_format(args.input)
    fmt_out = fmt_in if args.format == "auto" else args.format
    print(f"input : {args.input}  [{fmt_in}]")
    data = read_2048(args.input, fmt_in)
    iso, tmp = _open_iso(data)
    try:
        if _has(iso, INSTALL4):
            print("disc  : System Recovery CD1")
            changed = patch_cd1(data, iso, args.restorer,
                                not args.no_recovery, not args.no_restorer)
            write_output(args.output, data, fmt_out, args.input, fmt_in, changed)
        elif all(_has(iso, p) for p in APPCD_FILES):
            print("disc  : Application Restore CD (rebuild + APPRUN)")
            new2048 = build_appcd(iso, args.apprun)
            write_output(args.output, new2048, fmt_out, args.input, fmt_in, None)
        else:
            raise SystemExit("error: unrecognized recovery disc (no INSTALL4.EXE and no SONY.PAC)")
    finally:
        iso.close()
        os.unlink(tmp)

    print(f"output: {args.output}  [{fmt_out}]")
    verify(args.output)
    print("done.")


if __name__ == "__main__":
    main()
