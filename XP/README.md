# XP recovery patcher

Unlock a Sony VAIO **PCG-SRX7** (Windows XP-era) recovery CD by patching **your own**
original disc image. No Sony binaries ship here — the tool patches the files already in
your image. Source images used for this project came from the [Internet Archive](https://archive.org/details/pcg-srx7-recovery-cds). For now,
this tool and restore is only intended to work on a similar Vaio computer.

```sh
pip install pycdlib          # one-time; the only dependency

# System Recovery CD1  (patches INSTALL4.EXE + recovery.exe, swaps in the lock-free RESTORER.EXE)
python3 XP/patch_recovery_iso.py  cd1_original.iso  cd1_unlocked.iso

# Application Restore CD  (adds APPRUN.EXE, rewrites AUTORUN.INF; SONY.PAC verbatim)
python3 XP/patch_recovery_iso.py  apprestore_original.iso  apprestore_unlocked.iso
```

The tool **auto-detects** the disc type and the image's sector format, and writes the
patched image in the same format.

## Contents

- `patch_recovery_iso.py` — the patcher (self-contained; includes the 2352 EDC/ECC codec).
- `APPRUN.EXE` — launcher added to the Application Restore CD; it patches the installed
  `InstExec.exe` + `bin\kcap.exe` on C: at application-restore time.
- `RESTORER.EXE` — the lock-free image restorer swapped into System Recovery CD1.

(Both binaries are referenced automatically; override with `--restorer` / `--apprun`.)

## What it patches

| Disc | Change |
|------|--------|
| System Recovery CD1 | `INSTALL4.EXE` `@0x243c` `74`→`EB` (boot model screen); `recovery.exe` `@0x14b0` → `mov eax,1; ret` (VSRU gate); `RESTORER.EXE` → lock-free build, zero-padded to the original size so El Torito boot and the rest stay byte-identical |
| Application Restore CD | add `APPRUN.EXE`, `AUTORUN.INF` → `OPEN=APPRUN.EXE`; `SONY.PAC` verbatim |

## Formats & options

- **Input/output**: `2048`-byte ISO9660 (`.iso`) or raw Mode-1/`2352` dump (`.bin`); matched
  automatically, override with `--format 2048|2352`. For 2352, touched sectors get fresh
  EDC + Reed-Solomon ECC; a raw-2352 App CD re-encodes the whole image (~1–2 min), CD1 only
  the few patched sectors.
- `--no-recovery` / `--no-restorer` — skip those CD1 steps.
- The tool verifies the expected original bytes before patching (refuses a different build),
  is idempotent, and re-reads the output to confirm.
