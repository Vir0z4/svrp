#!/usr/bin/env python3
"""
mkrestoremedia.py -- repackage a Sony TCJN recovery-image set (SONY.IMG +
SONY.I01..I99 continuation parts) into ISO media sized for CD, DVD, or a
single thumbdrive image.

The parts are one CONTINUOUS compressed stream chopped at arbitrary byte
boundaries (verified format, RESTORER_REPLACEMENT_SPEC.md sections on the
TCJN container): every part carries a 0x200-byte TCJN header; +0x0c holds
the cumulative payload offset of that part (part 1 = 0, and the 4-byte
'ZLIB' tag at the start of part 1's payload counts toward it); +0x14 is
this part's payload length; +0x04/+0x08 are ~CRC32 header/payload
integrity fields checked by Sony's BLITTER. Re-splitting therefore only
re-cuts the payload and rewrites those fields -- the compressed stream
itself is preserved byte-for-byte, so any RESTORER.EXE (ours or Sony's)
accepts the result.

usage:
  mkrestoremedia.py INPUT -m cd|dvd|thumb|image [-o OUTDIR] [--prefix NAME]
                        [--input img|iso] [--span]
                        [--unlock] [--keep-parts] [--max-bytes N]
                        [--floppy PATH] [--data-only]

  INPUT   directory containing SONY.IMG/SONY.I01... (or any BASE.IMG set),
          or an ISO file containing them (extracted with xorriso).
  --input img  INPUT is a directory of part files (default)
  --input iso  INPUT is a directory of ISO images; a lone *.iso inside it
               is used directly, several need --span
  --span       multi-disc set: extract every ISO in INPUT and merge the
               BASE.IMG + BASE.I0X parts across discs (first IMG wins).
               e.g. bz570n = disc1of2 + disc2of2, each carrying part of
               the split stream.
  -m cd    one part per ISO, each <= a 700 MB CD-R (80 min, 737,280,000 B)
  -m dvd   one part per ISO, each <= a 4.7 GB DVD-R (4,469,664,000 B)
  -m thumb ONE ISO holding every part (ISO9660 per-file limit is 4 GiB);
           the thumbdrive itself just needs to hold one big file
  -m image ONE raw bootable disk image (prefix.usb.img): MBR + svrpmbr
           bootstrap, FAT boot volume + FAT32 IMG/ payload.  dd it to a
           stick; boots from IDE/SATA/USB identically (all INT13 LBA),
           and the payload mounts as a real DOS partition -- no CD driver
           involved, so it works even where UDVD2 cannot see the media.
  --unlock clear the BIOS-lock flag (+0x19) on every part header
  --keep-parts  leave the staged part files on disk (default: media only)
  --floppy PATH  boot floppy image to embed (default: auto-locate:
                 cd/boot/FLOPPY.IMG, else extract BOOT/FLOPPY.IMG from the
                 shipped RESTORCD.ISO next to the tool)
  --data-only   plain data ISO (no boot stack; legacy behavior)

By default the output ISOs are SELF-BOOTING recovery media: El Torito
FreeDOS floppy (RESTORER/MKENTFS/fdisk/format stack) + payload under
IMG/, which the restorer menu auto-finds (<drv>:\\IMG\\SONY.IMG).

ISOs are written via xorriso (streaming; no multi-GB in-RAM ISO builds).

VERIFICATION (2026-12-07): re-split of the srx7 FAT32 set (1,495,789,295 B
payload) produced byte-identical concatenated streams, correct +0x0c/+0x14/
index/CRC fields, and restorer_host restores from the re-split parts to a
volume byte-identical to the restore from the originals (fsck.fat clean,
25,134 files). A FreeDOS VM booted the generated thumb ISO, found and
probed the image (4.3 GB FAT32), and began the chain read correctly.
NOTE: do NOT expect a full VM restore from CD media -- QEMU emulates the
UDVD2.SYS ATAPI PIO path at ~200 KB/s (same per-word-port-I/O artifact as
the documented SeaBIOS INT13 bottleneck), so multi-GB CD restores take
hours in the harness but minutes on real 24-40x VAIO hardware. Verify
media at host level (restorer_host) and treat VM CD reads as smoke tests.
"""
import argparse
import glob
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

HDR = 0x200
MEDIA = {'cd': 737_280_000, 'dvd': 4_469_664_000,
         'thumb': 4_000_000_000,    # thumb/image: per-PART cap, one file
         'image': 4_000_000_000}
SLACK = 5_000_000                    # ISO9660 + boot stack + fs overhead

def ncrc(b: bytes) -> int:
    return (~zlib.crc32(b)) & 0xFFFFFFFF

def u32(b, off):
    return struct.unpack_from('<I', b, off)[0]

# ---------------- input ----------------

def find_parts_dir(d, fatal=True):
    """BASE.IMG + BASE.I01..I99 (case-insensitive); returns (base, [paths]).
    With fatal=False returns None instead of exiting when no group exists."""
    ents = {}
    for e in os.listdir(d):
        p = os.path.join(d, e)
        if not os.path.isfile(p):
            continue
        up = e.upper()
        if '.' not in up:
            continue
        stem, ext = up.rsplit('.', 1)
        if ext == 'IMG' or (len(ext) == 3 and ext[0] == 'I'
                            and ext[1:].isdigit()):
            ents.setdefault(stem, []).append((ext, p, e))
    best = None
    for stem, lst in ents.items():
        if not any(ext == 'IMG' for ext, _, _ in lst):
            continue
        total = sum(os.path.getsize(p) for _, p, _ in lst)
        if best is None or total > best[0]:
            # Largest .IMG group wins: discs may carry several groups
            # (SONY.* OS volume + RCVPRT.IMG recovery partition); the OS
            # volume is the restore payload. (listdir order is arbitrary.)
            best = (total, stem, lst)
    if not best:
        if fatal:
            sys.exit(f'error: no BASE.IMG found in {d} (checked for SONY.IMG etc.)')
        return None
    _, stem, lst = best
    lst.sort(key=lambda t: (t[0] != 'IMG', t[0]))
    ordered = [p for _, p, _ in lst]
    # sanity: contiguous I01.. chain
    for i, p in enumerate(ordered):
        ext = os.path.basename(p).upper().rsplit('.', 1)[1]
        want = 'IMG' if i == 0 else 'I%02d' % i
        if ext != want:
            print(f'warning: part chain at {stem}: expected {want}, found {ext} '
                  f'({os.path.basename(p)}) -- using discovery order anyway',
                  file=sys.stderr)
            break
    return stem, ordered

def extract_iso(iso, outdir):
    r = subprocess.run(['xorriso', '-osirrox', 'on', '-indev', iso,
                        '-extract', '/', outdir],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit('error: xorriso failed to extract %s:\n%s' % (iso, r.stderr))

# ---------------- header model ----------------

def read_header(path):
    with open(path, 'rb') as f:
        h = f.read(HDR)
    if len(h) < HDR or h[:4] != b'TCJN':
        sys.exit(f'error: {path} is not a TCJN part (bad magic)')
    return h

def make_header(template, index, cumulative, paylen, unlock):
    h = bytearray(template)
    h[0x0c:0x10] = struct.pack('<I', cumulative)
    h[0x14:0x18] = struct.pack('<I', paylen)
    h[0x18] = index & 0xFF                 # part index byte
    if unlock:
        h[0x19] = 0x00                     # BIOS-lock flag
    h[0x04:0x08] = b'\x00\x00\x00\x00'
    h[0x04:0x08] = struct.pack('<I', ncrc(bytes(h[0x08:HDR])))
    return bytes(h)

# ---------------- re-split (streaming) ----------------

def resplit(parts, outdir, base, max_payload, unlock):
    """Concatenate all part payloads and re-cut at max_payload boundaries.
    Returns list of (out_path, payload_len)."""
    template = read_header(parts[0])
    # verify the source chain so we fail loudly on weird inputs
    cum = 0
    for i, p in enumerate(parts):
        h = read_header(p)
        src_cum = u32(h, 0x0c)
        if src_cum != cum:
            print(f'warning: {p}: header cumulative {src_cum} != computed {cum} '
                  f'(continuing; stream order is authoritative)', file=sys.stderr)
        cum += os.path.getsize(p) - HDR

    outs = []
    idx = 0
    wpath = None
    wf = None
    paylen = 0
    written_total = 0
    ext = lambda i: 'IMG' if i == 0 else 'I%02d' % i

    def open_part(i):
        nonlocal wpath, wf, paylen
        wpath = os.path.join(outdir, '%s.%s' % (base.upper(), ext(i).lower()))
        wf = open(wpath, 'wb')
        wf.write(make_header(template, i, written_total, 0, unlock))
        paylen = 0

    def close_part(i):
        nonlocal wf, written_total
        # patch +0x14 payload length and +0x08 payload CRC now that we know them
        hdr = bytearray(read_header(wpath))
        hdr[0x14:0x18] = struct.pack('<I', paylen)
        if unlock:
            hdr[0x19] = 0x00
        hdr[0x04:0x08] = b'\x00\x00\x00\x00'
        with open(wpath, 'rb') as rf:
            rf.seek(HDR)
            pcrc = 0
            while True:
                chunk = rf.read(1 << 20)
                if not chunk:
                    break
                pcrc = zlib.crc32(chunk, pcrc)
        hdr[0x08:0x0c] = struct.pack('<I', (~pcrc) & 0xFFFFFFFF)
        hdr[0x04:0x08] = struct.pack('<I', ncrc(bytes(hdr[0x08:HDR])))
        with open(wpath, 'r+b') as f:
            f.seek(0)
            f.write(bytes(hdr))
        outs.append((wpath, paylen))
        written_total += paylen
        wf.close()

    open_part(0)
    for p in parts:
        with open(p, 'rb') as f:
            f.seek(HDR)
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                pos = 0
                while pos < len(chunk):
                    room = max_payload - paylen
                    take = min(room, len(chunk) - pos)
                    wf.write(chunk[pos:pos + take])
                    paylen += take
                    pos += take
                    if paylen >= max_payload:
                        close_part(idx)
                        idx += 1
                        open_part(idx)
    if paylen > 0:
        close_part(idx)
    else:                       # last close left an empty header-only part
        os.remove(wpath)
    return outs

# ---------------- ISO burn ----------------

def find_floppy():
    """Locate the RESTOR boot floppy: build tree first, else the shipped
    RESTORCD.ISO next to this tool (public layout) or under restor/out."""
    here = os.path.dirname(os.path.abspath(__file__))
    env = os.environ.get('SVRP_FLOPPY')
    if env:
        return env if os.path.isfile(env) else None
    img = os.path.join(here, '..', 'cd', 'boot', 'FLOPPY.IMG')
    if os.path.isfile(img):
        return os.path.abspath(img)
    for iso in (os.path.join(here, '..', 'RESTORCD.ISO'),
                os.path.join(here, '..', 'out', 'RESTORCD.ISO')):
        if not os.path.isfile(iso):
            continue
        td = tempfile.mkdtemp(prefix='mkmm-fl-')
        r = subprocess.run(['xorriso', '-osirrox', 'on', '-indev', iso,
                            '-extract', '/BOOT/FLOPPY.IMG', td],
                           capture_output=True, text=True)
        f = os.path.join(td, 'BOOT', 'FLOPPY.IMG')
        if r.returncode == 0 and os.path.isfile(f):
            return f
    return None


def burn_iso(staged_files, isopath, volid, floppy=None):
    with tempfile.TemporaryDirectory(prefix='mkmm-') as td:
        img = os.path.join(td, 'IMG')
        os.makedirs(img)
        for src in staged_files:
            shutil.copy(src, os.path.join(img, os.path.basename(src)))
        args = ['xorriso', '-as', 'mkisofs', '-o', isopath, '-V', volid,
                '-iso-level', '4', '-J', '-R']
        if floppy:
            boot = os.path.join(td, 'BOOT')
            os.makedirs(boot)
            shutil.copy(floppy, os.path.join(boot, 'FLOPPY.IMG'))
            args += ['-b', 'BOOT/FLOPPY.IMG', '-c', 'BOOT/BOOTCAT.BIN',
                     '-boot-load-size', '1']
            readme = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  '..', 'README.md')
            if os.path.isfile(readme):
                docs = os.path.join(td, 'DOCS')
                os.makedirs(docs)
                shutil.copy(readme, os.path.join(docs, 'README.TXT'))
        args += [td]
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit('error: xorriso mkisofs failed:\n%s' % r.stderr)

# ---------------- USB disk image (bus-independent boot) ----------------

def find_mbr_code():
    here = os.path.dirname(os.path.abspath(__file__))
    for rel in ('../restorer/mbr/svrpmbr.bin',            # public: XP/restor/tools
                '../../srx7/restorer/mbr/svrpmbr.bin',    # private: restor/tools
                '../../restorer/mbr/svrpmbr.bin'):
        f = os.path.join(here, rel)
        if os.path.isfile(f):
            return f
    return None


def build_usb_image(parts, outpath, floppy_path, mbr_path, docs_readme=None):
    """Raw MBR disk image: p1 = our FAT12 boot floppy (BPB re-patched for
    LBA disk boot: media F8, 63/16 geometry fields, hidden=2048, drive=0x80
    -- the FreeDOS bootstrap is EDD-aware, so all reads go INT13 LBA and the
    media works on IDE, SATA/AHCI and USB identically), p2 = FAT32 holding
    IMG/<parts> + DOCS. dd-able to any stick >= size."""
    # Track-aligned starts (head 1, sector 1 under 16/63) so the FreeDOS
    # kernel's partition sanity pass is happy: 63 = cyl0/h1/s1,
    # 3087 = cyl3/h1/s1 (p1 spans 63..2942).
    P1_LBA, P1_SECT = 63, 2880
    P2_LBA = 3087
    payload = sum(os.path.getsize(x) for x in parts)
    p2_sect = int(payload * 1.02) // 512 + 40960
    total = ((P2_LBA + p2_sect) * 512 + 4095) // 4096 * 4096

    p1 = bytearray(open(floppy_path, 'rb').read())
    if len(p1) != 1474560:
        sys.exit('error: unexpected floppy size %d' % len(p1))
    p1[0x15] = 0xF8
    struct.pack_into('<H', p1, 0x18, 63)       # sectors/track
    struct.pack_into('<H', p1, 0x1A, 16)       # heads
    struct.pack_into('<I', p1, 0x1C, P1_LBA)   # hidden sectors = part LBA
    struct.pack_into('<H', p1, 0x13, P1_SECT)  # total sectors (volume)
    p1[0x24] = 0x80                            # physical drive number

    mbr = bytearray(512)
    code = open(mbr_path, 'rb').read(0x1BE)
    mbr[:len(code)] = code

    def chs(lba):
        c = min(1023, lba // (16 * 63)); h = (lba // 63) % 16
        s = lba % 63 + 1
        return bytes([h, (s & 0x3F) | ((c >> 8) & 0xC0), c & 0xFF])

    def ent(boot, typ, lba, sect):
        return (bytes([boot]) + chs(lba) + bytes([typ]) +
                chs(lba + sect - 1) + struct.pack('<II', lba, sect))

    mbr[446:462] = ent(0x80, 0x01, P1_LBA, P1_SECT)
    mbr[462:478] = ent(0x00, 0x0C, P2_LBA, p2_sect)
    mbr[510:512] = b'\x55\xAA'

    with open(outpath, 'wb') as f:
        f.truncate(total)
    with open(outpath, 'r+b') as f:
        f.seek(0); f.write(mbr)
        f.seek(P1_LBA * 512); f.write(p1)

    off = P2_LBA * 512
    spec = '%s@@%d' % (outpath, off)
    r = subprocess.run(['mformat', '-i', spec, '-h', '16', '-s', '63',
                        '-T', str(p2_sect), '-c', '8', '-F', '::'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit('error: mformat failed:\n%s' % (r.stderr or r.stdout))
    r = subprocess.run(['mmd', '-i', spec, '::/IMG'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit('error: mmd failed: %s' % r.stderr)
    for src in parts:
        r = subprocess.run(['mcopy', '-o', '-i', spec, src, '::/IMG/'],
                           capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit('error: mcopy %s failed: %s' % (src, r.stderr))
    if docs_readme and os.path.isfile(docs_readme):
        subprocess.run(['mmd', '-i', spec, '::/DOCS'], capture_output=True)
        subprocess.run(['mcopy', '-o', '-i', spec, docs_readme, '::/DOCS/README.TXT'],
                       capture_output=True)
    return total


# ---------------- main ----------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument('input', help='directory or ISO containing BASE.IMG + parts')
    ap.add_argument('-m', '--media', choices=MEDIA, required=True)
    ap.add_argument('-o', '--outdir', default='.', help='output directory')
    ap.add_argument('--prefix', default=None,
                    help='ISO name prefix (default: image base, lowercased)')
    ap.add_argument('--input', dest='in_kind', choices=('img', 'iso'),
                    default='img',
                    help='input kind when INPUT is a directory: IMG/I0X part '
                         'files (default) or ISO image(s) to extract')
    ap.add_argument('--span', action='store_true',
                    help='with --input iso: INPUT is a directory holding a '
                         'multi-disc set; extract every *.iso and merge the '
                         'BASE.IMG/BASE.I0X parts across discs (first IMG '
                         'wins; e.g. bz570n disc1of2 + disc2of2)')
    ap.add_argument('--unlock', action='store_true',
                    help='clear the +0x19 BIOS-lock flag on every part')
    ap.add_argument('--keep-parts', action='store_true',
                    help='keep the re-split part files in the output dir')
    ap.add_argument('--max-bytes', type=int, default=None,
                    help='override per-part payload cap')
    ap.add_argument('--floppy', default=None,
                    help='boot floppy image to embed (default: auto-locate)')
    ap.add_argument('--data-only', action='store_true',
                    help='plain data ISO: no El Torito boot stack (legacy)')
    a = ap.parse_args()

    floppy = None
    if not a.data_only:
        floppy = a.floppy or find_floppy()
        if not floppy:
            sys.exit('error: no boot floppy found (run cd/build_cd.sh, or '
                     'RESTORCD.ISO must sit next to this tool, or pass '
                     '--floppy PATH; use --data-only to skip booting)')

    tmp = tempfile.mkdtemp(prefix='mkmm-in-')
    try:
        if os.path.isfile(a.input):
            srcdir = os.path.join(tmp, 'iso')
            os.makedirs(srcdir)
            extract_iso(a.input, srcdir)
        elif a.in_kind == 'img':
            srcdir = a.input
        else:
            isos = sorted(glob.glob(os.path.join(a.input, '*.iso')) +
                          glob.glob(os.path.join(a.input, '*.ISO')))
            if not isos:
                sys.exit('error: --input iso: no .iso files in %s' % a.input)
            if len(isos) > 1 and not a.span:
                sys.exit('error: %d ISOs in %s -- a multi-disc set needs '
                         '--span (or point INPUT at a single .iso file)'
                         % (len(isos), a.input))
            srcdir = os.path.join(tmp, 'merged')
            os.makedirs(srcdir)

            def part_files(d):
                out = []
                for e in os.listdir(d):
                    p = os.path.join(d, e)
                    if not os.path.isfile(p) or '.' not in e.upper():
                        continue
                    ext = e.upper().rsplit('.', 1)[1]
                    if ext == 'IMG' or (len(ext) == 3 and ext[0] == 'I'
                                        and ext[1:].isdigit()):
                        out.append(p)
                return out

            for n, iso in enumerate(isos):
                d = os.path.join(tmp, 'iso%d' % n)
                os.makedirs(d)
                extract_iso(iso, d)
                got = part_files(d)
                if not got:
                    print('note: no image parts in %s (skipped)' % iso)
                    continue
                for p in got:
                    dst = os.path.join(srcdir, os.path.basename(p))
                    if os.path.exists(dst):
                        continue        # first disc's copy wins (dedupe)
                    try:
                        os.link(p, dst)
                    except OSError:
                        shutil.copyfile(p, dst)
                print('span: %s contributed %d part file(s)'
                      % (os.path.basename(iso), len(got)))
        base, parts = find_parts_dir(srcdir)
        print('source set: base=%s parts=%d total_payload=%d'
              % (base, len(parts),
                 sum(os.path.getsize(p) - HDR for p in parts)))

        cap = a.max_bytes if a.max_bytes else MEDIA[a.media] - SLACK
        partdir = os.path.join(a.outdir, base.lower() + '-parts')
        os.makedirs(partdir, exist_ok=True)
        outs = resplit(parts, partdir, base, cap, a.unlock)
        print('re-split: %d parts (cap %d B each)' % (len(outs), cap))

        prefix = (a.prefix or base).lower()
        if a.media == 'thumb':
            iso = os.path.join(a.outdir, prefix + '.iso')
            burn_iso([p for p, _ in outs], iso, (base + '_REC')[:32].upper(),
                     floppy)
            print('wrote %s (%d B)' % (iso, os.path.getsize(iso)))
        elif a.media == 'image':
            mbrbin = find_mbr_code()
            if not mbrbin:
                sys.exit('error: --media image needs svrpmbr.bin '
                         '(restorer/mbr/svrpmbr.bin not found)')
            if not floppy:
                sys.exit('error: --media image needs a boot floppy image '
                         '(see --floppy)')
            usb = os.path.join(a.outdir, prefix + '.usb.img')
            here = os.path.dirname(os.path.abspath(__file__))
            total = build_usb_image([p for p, _ in outs], usb, floppy,
                                    mbrbin,
                                    os.path.join(here, '..', 'README.md'))
            print('wrote %s (%d B) -- dd to a stick >= %d GB; boots '
                  'from IDE/SATA/USB (bus-independent LBA)'
                  % (usb, total, (total + 999_000_000) // 1_000_000_000))
        else:
            for i, (p, n) in enumerate(outs):
                iso = os.path.join(a.outdir, '%s_disc%02d.iso' % (prefix, i + 1))
                burn_iso([p], iso, ('RECDISC%d' % (i + 1))[:32], floppy)
                print('wrote %s (%d B, payload %d B)'
                      % (iso, os.path.getsize(iso), n))
        if not a.keep_parts:
            shutil.rmtree(partdir)
        else:
            print('parts kept in %s' % partdir)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == '__main__':
    main()
