# Sony VAIO Recovery Patcher (SVRP)
![GitHub release (latest by date)](https://img.shields.io/github/v/release/vir0z4/svrp)
![GitHub all releases](https://img.shields.io/github/downloads/vir0z4/svrp/total)
![GitHub issues](https://img.shields.io/github/issues/vir0z4/svrp)
![GitHub](https://img.shields.io/github/license/vir0z4/svrp)

SVRP patches Sony VAIO recovery media **to bypass Sony's model checks**, so a recovery can run
on a VAIO other than the exact unit it was made for. This repository has two parts:

- **[Vista / 7 / 8 patcher](Vista_Win7/)** — the original SVRP: a GUI/batch tool that patches
  split WIM (`.sny`) and application (`.mod`) files. Described below.
- **[XP recovery patcher](XP/)** — a new, **early-development** tool for Windows XP-era recovery
  discs. See the caveats directly below.

---

## XP recovery patcher ([`XP/`](XP/)) — early development

[`XP/`](XP/) contains a small cross-platform Python tool (`patch_recovery_iso.py`, requires
[`pycdlib`](https://pypi.org/project/pycdlib/)) that takes an **original** XP-era recovery disc
image and writes a patched copy that bypasses the boot-time and installer model/BIOS locks — it
patches the files already in your image, so no Sony binaries are shipped. See
**[XP/README.md](XP/README.md)** for usage.

> **Status — early development, narrow support.**
> - It currently unlocks recoveries for a **single machine model: the Sony VAIO PCG-SRX7**
>   (both its *System Recovery* CD and its *Application Restore* CD). Other models and eras are
>   not supported yet.
> - The Sony recovery and installer read the machine's identity from VAIO **firmware (BIOS/DMI)**,
>   so an unlocked recovery **fully works only on genuine VAIO hardware**. On non-VAIO PCs — or in
>   a virtual machine — that firmware isn't present, so the recovery flow cannot complete.

---

## Vista / 7 / 8 patcher ([`Vista_Win7/`](Vista_Win7/))

### GUI version

*SVRP* is a utility designed to patch and combine split WIM (.sny) and .mod files from Sony VAIO recoveries, **in order to bypass Sony's model checks**. This tool can be used when the recovery discs refuse to install, as they were not made on the unit they are trying to be installed on.

It can patch **.sny** files, which contain the Windows installation in form of a WIM, and **.mod** files, which are applications (most of the VAIO apps, and others). 

This part does not support Windows 98, ME, 2000 or XP recoveries — most if not all Vista, 7, and 8 recoveries are supported. (XP-era PCG-SRX7 recoveries are handled separately by the **[XP recovery patcher](XP/)** above.)

![SVRP GUI Screenshot](https://vaiolibrary.com/images/c/ce/SVRP_main_crop.png)

The GUI version is **easier and faster to use** compared to the batch version, and it features an auto .mod patcher which detects all the .mod files in a folder, and automatically patches all of them.

The tool and its files live in [`Vista_Win7/`](Vista_Win7/).

## Documentation

**Please visit the [documentation](https://svrp.vaiolibrary.com).**

SVRP must be installed in the default location (C:\SVRP).

For support, please join the [SonyPlaza](https://discord.gg/bF9BgTzqZk) Discord server and talk to us on the #vaio channel.

## Miscellaneous Informations

The XP recovery patch tool was developed with assistance from AI and reverse engineering tools by Scribble.

The Vista/Win7 patch tool was developed with Python and batch, and was packaged to a standalone exe by Nuitka.

[wimlib-imagex](https://wimlib.net) (version 1.14.3) is the tool of choice for exporting and extracting WIMs. It is used over Microsoft's ImageX as it offers more functionality, stability, and has a considerably higher success rate.

Sony Vaio MOD Patcher (patchmod.exe) is used to patch .sny and .mod files, in order for wimlib-imagex to be able to recognize them. Original source of this program is currently unknown, as it was originally published on the now defunct NotebookReview forums.

This patching method was discovered by a NotebookReview forum user named "madurai_tiger". Download link to the original tool [here](https://drive.google.com/file/d/1YD7bDr-aW9nuFUKLNVEx94GMLfDBNo_b/view?usp=sharing). The original tool is not automated, and it fails to put together some split WIM files correctly, as it uses Microsoft's ImageX instead of the better wimlib-imagex.
