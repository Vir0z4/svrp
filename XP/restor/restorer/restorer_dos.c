/*
 * restorer_dos.c — 16-bit REAL-MODE DOS front end for restorer_core.
 *
 * NO DOS extender. The program runs in pure real mode, so the SAME binary
 * runs under QEMU/SeaBIOS and on the real VAIO (Phoenix BIOS, DOS 7.1 ME-J),
 * using the same real-mode services — no DPMI, no protected<->real thunking.
 * This removes the extender "mirror image" problem (DOS/32A worked only in the
 * VM, CauseWay only on hardware) and the whole DPMI machinery (INT 31h/0300,
 * PM-INT21, GS/FS re-arm, INT 24h traps) that caused the hardware #GP faults.
 *
 *   - Block I/O : INT 13h directly. Extended LBA (AH=42h/43h, DAP at DS:SI)
 *                 when the BIOS reports extensions (AH=41h), else CHS
 *                 (AH=02h/03h, buffer at ES:BX). The core's buffers already
 *                 live in conventional memory (real mode), so INT 13h reads/
 *                 writes them in place — no bounce buffer. Transfers are
 *                 capped so a single INT 13h never crosses a 64 KiB physical
 *                 boundary and never exceeds 127 sectors.
 *   - File I/O  : standard C stdio (fopen/fread/fclose) = DOS INT 21h /
 *                 MSCDEX, exactly as real-mode DOS does it.
 *
 * Build: wcc -bt=dos -ml -ox ... ; wlink system dos (16-bit real-mode .EXE).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <i86.h>
#include <conio.h>
#include <dos.h>
#include <io.h>
#include <process.h>
#include "restorer.h"

/* ------------------------------------------------------------------ */
/* INT 13h block transport (real mode)                                 */
/* ------------------------------------------------------------------ */

/* 16-byte Disk Address Packet for EDD AH=42h/43h. Static => a fixed, known
 * conventional-memory address the BIOS can read via DS:SI. */
static unsigned char dap[16];

static int      lba_ext[2]   = { -1, -1 };   /* per drive 0x80/0x81 cache */
static unsigned chs_spt[2]   = { 0, 0 };
static unsigned chs_heads[2] = { 0, 0 };

static int drv_idx(unsigned drive) { return (drive & 0x7F) ? 1 : 0; }

static int has_lba_ext(unsigned drive)
{
    union REGS r;
    int idx = drv_idx(drive);
    if (lba_ext[idx] >= 0)
        return lba_ext[idx];
    r.x.ax = 0x4100;
    r.x.bx = 0x55AA;
    r.h.dl = (unsigned char)drive;
    int86(0x13, &r, &r);
    if (!r.x.cflag && r.x.bx == 0xAA55) {
        lba_ext[idx] = 1;
        return 1;
    }
    /* AH=41 says no, but some BIOSes (SeaBIOS on non-IDE-mapped drives)
     * still implement AH=42/43 for the drive without advertising it.
     * Ask directly: one EDD read of LBA 0 into scratch.  This decides
     * the whole transfer-path question, so a false negative here costs
     * minutes of raw-taskfile timeouts on the wrong bus. */
    {
        static unsigned char dap[16], scratch[512];
        struct SREGS ss;
        dap[0] = 0x10; dap[1] = 0; dap[2] = 1; dap[3] = 0;
        dap[4] = FP_OFF((void __far *)scratch);
        dap[5] = FP_OFF((void __far *)scratch) >> 8;
        dap[6] = FP_SEG((void __far *)scratch);
        dap[7] = FP_SEG((void __far *)scratch) >> 8;
        dap[8] = dap[9] = dap[10] = dap[11] = 0;
        dap[12] = dap[13] = dap[14] = dap[15] = 0;
        segread(&ss);
        r.x.ax = 0x4200;
        r.x.cx = 0;
        r.x.si = FP_OFF((void __far *)dap);
        ss.ds  = FP_SEG((void __far *)dap);
        r.h.dl = (unsigned char)drive;
        int86x(0x13, &r, &r, &ss);
        lba_ext[idx] = r.x.cflag ? 0 : 1;
    }
    return lba_ext[idx];
}

static void get_chs(unsigned drive)
{
    union REGS r;
    int idx = drv_idx(drive);
    if (chs_spt[idx])
        return;
    r.h.ah = 0x08;
    r.h.dl = (unsigned char)drive;
    r.h.dh = 0;
    int86(0x13, &r, &r);
    if (!r.x.cflag) {
        chs_spt[idx]   = r.x.cx & 0x3F;
        chs_heads[idx] = r.h.dh + 1u;
    }
    if (!chs_spt[idx])   chs_spt[idx]   = 63;
    if (!chs_heads[idx]) chs_heads[idx] = 255;
}

/* One INT 13h transfer of `n` sectors (n<=127, guaranteed by caller not to
 * cross a 64 KiB boundary). `seg:off` already normalised (off small). */

static unsigned inb_(unsigned p)
{
    unsigned v = 0;
    _asm {
        mov  dx, p
        xor  ax, ax
        in   al, dx
        mov  v, ax
    }
    return v;
}
static void outb_(unsigned p, unsigned v)
{
    _asm {
        mov  dx, p
        mov  al, BYTE PTR v
        out  dx, al
    }
}
static unsigned inw_(unsigned p)
{
    unsigned v = 0;
    _asm {
        mov  dx, p
        in   ax, dx
        mov  v, ax
    }
    return v;
}

/* Direct IDE taskfile path (PIO32, `rep outsd/insd`).                 */
/* QEMU's per-word port I/O makes SeaBIOS INT13 the bottleneck in VMs; */
/* 32-bit data-port moves halve that, and the whole path is guarded:   */
/* probe once per drive; any error -> INT13 reset + permanent EDD.     */
/* Only 28-bit LBA (P3-era drives); higher LBAs use EDD.               */
/* ------------------------------------------------------------------ */
static signed char ide_state[4] = { -2, -2, -2, -2 };  /* -2 unknown, -1 EDD, >=0 direct ok */

static unsigned long tick_now(void)
{ return *(volatile unsigned long __far *)MK_FP(0x0040, 0x006C); }

static int ide_wait(unsigned base, unsigned want_drq)
{
    /* Iteration-bounded: the caller may hold IF=0, which freezes the
       BIOS tick counter. ~20M status reads is ~20 s on QEMU and on
       P3-era hardware (port I/O >= 0.5 us). */
    unsigned long spins = 0;
    for (;;) {
        unsigned st = inb_(base + 7);
        if (st & 0x01)
            return -1;                       /* ERR */
        if (!(st & 0x80)) {                  /* !BSY */
            if (!want_drq)
                return 0;
            if (st & 0x08)
                return 0;                    /* DRQ (bit 3; 0x40 is DRDY) */
        }
        if (++spins > 20000000UL)
            return -1;                       /* timeout */
    }
}

static void ide_outsd(unsigned port, unsigned s, unsigned o, unsigned n)
{
    _asm {
        push ds
        mov  bx, s
        mov  ds, bx
        mov  bx, o
        mov  si, bx
        mov  dx, port
        mov  cx, n
        cld
        rep outsd
        pop  ds
    }
}

static void ide_insd(unsigned port, unsigned s, unsigned o, unsigned n)
{
    _asm {
        push es
        mov  bx, s
        mov  es, bx
        mov  bx, o
        mov  di, bx
        mov  dx, port
        mov  cx, n
        cld
        rep insd
        pop  es
    }
}

static int dma_fail_why = 0;

/* ATA software reset on the bus owning `base` (SRST via the alternate
 * control register).  Clears any pending command/DRQ state -- after
 * reading (or partially draining) IDENTIFY data, QEMU leaves a device
 * that ignores every subsequent command until reset. */
static void ide_srst(unsigned base)
{
    unsigned ctl = (base == 0x170u) ? 0x376u : 0x3F6u;
    unsigned long k;
    outb_(ctl, 0x04);
    for (k = 0; k < 200u; k++) inb_(base + 7);
    outb_(ctl, 0x00);
    for (k = 0; k < 3000000UL && (inb_(base + 7) & 0x80); k++)
        ;
}

static int ide_probe(unsigned drive)         /* 1 ok, 0 use EDD */
{
    unsigned base = (drive & 2) ? 0x170u : 0x1F0u;
    unsigned char al, ch, dh;
    unsigned short w[256];
    unsigned i;

    if (drive < 0x80 || drive > 0x83)
        return 0;
    outb_(base + 6, (unsigned char)(0xA0 | 0x40 | ((drive & 1) << 4)));
    outb_(base + 1, 0); outb_(base + 2, 0);
    outb_(base + 3, 0); outb_(base + 4, 0);
    outb_(base + 5, 0);
    outb_(base + 7, 0xEC);
    {
        unsigned long t0 = tick_now();
        while (inb_(base + 7) & 0x80)
            if (tick_now() - t0 > 20UL) return 0;
    }
    if (inb_(base + 7) & 0x01) return 0;
    al = inb_(base + 1); ch = inb_(base + 4); dh = inb_(base + 6);
    if (al == 0x14 || (ch == 0xEB && dh == 0x96)) return 0;   /* ATAPI */
    if (al != 0 || (dh & 0xA0) != 0xA0) return 0;
    if (!(inb_(base + 7) & 0x08))                          /* wait DRQ */
        if (ide_wait(base, 1) != 0) return 0;
    for (i = 0; i < 256; i++)
        w[i] = inw_(base);
    /* QEMU only advances the data pointer while DRQ is set, and a read
       issued a microsecond early returns 0 without consuming: drain
       until DRQ actually drops, else the IDENTIFY buffer is still
       pending and QEMU ignores every later command (BSY hangs). */
    {
        unsigned long spins3 = 0;
        while ((inb_(base + 7) & 0x08) && ++spins3 < 200000UL)
            inw_(base);
    }
    /* after draining 256 words QEMU clears DRQ itself (status 0x50);
       do NOT send further commands here — an unimplemented opcode
       corrupts the drive state */
    if (w[0] & 0x8000) { ide_srst(base); return 0; }          /* not ATA */
    /* A floating/empty port answers IDENTIFY with all zeros: config 0 and
     * no sector count.  A real ATA disk always reports a geometry or a
     * sector count.  Accepting the zeros used to send SATA-VM drives into
     * 160s of DMA timeouts against an empty bus. */
    if (!(w[0] & 0x7FFFu) && !w[55] && !w[57] && !w[60] && !w[61]) {
        ide_srst(base);
        return 0;
    }
    {
        /* 48-bit-only drives report no 28-bit capacity (w60/61) and no
         * CHS (w54/57); our taskfile path is 28-bit, so those go to EDD.
         * A drive reporting a REAL 28-bit max (even a small VM disk) is
         * fine -- per-transfer bounds in ide_xfer catch overruns.  The
         * old test (max28 < 0x0FFFFFFF -> EDD) rejected every QEMU VM
         * disk and cost ~30x write throughput on the IDE bus. */
        if (!w[60] && !w[61] && !w[57]) { ide_srst(base); return 0; }
    }
    ide_srst(base);
    return 1;
}

static int ide_xfer(int wr, unsigned drive, unsigned long lba, unsigned n,
                    unsigned s, unsigned o)
{
    unsigned base = (drive & 2) ? 0x170u : 0x1F0u;
    unsigned ctl  = (drive & 2) ? 0x376u : 0x3F6u;
    unsigned i;
    if (lba + n > 0x0FFFFFFFUL)
        return -1;                       /* beyond 28-bit: EDD */
    /* Run the whole handshake with IF=0: a DRQ-driven IRQ14 per sector
       otherwise costs a VM-exit/interrupt-delivery cycle each sector
       under a hypervisor. (CTL=0x00 leaves nIEN (bit 1) clear, i.e.
       INTRQ enabled; the IRQ stays pending at the PIC until sti.) */
    outb_(ctl, 0x00);
    _asm { cli }
    if (ide_wait(base, 0) != 0) { _asm { sti } return -1; }
    outb_(base + 6, (unsigned char)(0xA0 | 0x40 | ((drive & 1) << 4) |
                                       ((lba >> 24) & 0x0F)));
    outb_(base + 2, (unsigned char)n);          /* 0x1F2 sector count */
    outb_(base + 3, (unsigned char)lba);        /* 0x1F3 LBA0 */
    outb_(base + 4, (unsigned char)(lba >> 8)); /* 0x1F4 LBA1 */
    outb_(base + 5, (unsigned char)(lba >> 16));/* 0x1F5 LBA2 */
    outb_(base + 7, (unsigned char)(wr ? 0x30 : 0x20));
    for (i = 0; i < n; i++) {
        if (ide_wait(base, 1) != 0) { _asm { sti } return -1; }
        if (wr) ide_outsd(base, s, o + i * 512u, 128u);
        else    ide_insd(base, s, o + i * 512u, 128u);
        if (wr && ide_wait(base, 0) != 0) { _asm { sti } return -1; }
    }
    if (ide_wait(base, 0) != 0) { _asm { sti } return -1; }
    if (inb_(base + 7) & 0x01) { _asm { sti } return -1; }
    _asm { sti }
    return 0;
}


/* ------------------------------------------------------------------ */
/* MWDMA via the standard PCI IDE bus-master interface (BAR4/BMIF).    */
/* QEMU commits an entire command (up to 64 KB) in one host write,     */
/* versus one O_DIRECT write per sector under PIO — this is the path   */
/* to >2 MB/s in VMs. Gated hard: only a PCI IDE BMIF with vendor      */
/* 8086 (Intel PIIX/ICH — the P3-era boards that definitely implement  */
/* the standard correctly) enables it; anything else keeps the PIO    */
/* taskfile path, and any DMA anomaly drops back to PIO permanently.   */
/* ------------------------------------------------------------------ */
static signed char dma_state = -2;        /* -2 unknown, -1 off, 0..3 per-drive ok */

static unsigned bm_base = 0;

static unsigned long inl_(unsigned p)
{
    unsigned long v = 0;
    _asm {
        mov  dx, p
        in   eax, dx
        mov  v, eax
    }
    return v;
}
static void outl_(unsigned p, unsigned long v)
{
    _asm {
        mov  dx, p
        mov  eax, DWORD PTR v
        out  dx, eax
    }
}

static unsigned long pci_cfg_r(unsigned bdf, unsigned reg)
{
    outl_(0xCF8u, 0x80000000UL | ((unsigned long)bdf << 8) | reg);
    return inl_(0xCFCu);
}
static void pci_cfg_w(unsigned bdf, unsigned reg, unsigned long v)
{
    outl_(0xCF8u, 0x80000000UL | ((unsigned long)bdf << 8) | reg);
    outl_(0xCFCu, v);
}

static int dma_probe(void)               /* 1 = BMIF usable, bm_base set */
{
    unsigned dev, fn;
    for (dev = 0; dev < 32u; dev++) {
        for (fn = 0; fn < 8u; fn++) {
            unsigned bdf = (dev << 3) | fn;
            unsigned long vid = pci_cfg_r(bdf, 0x00);
            unsigned long cls;
            unsigned long bar4;
            if ((vid & 0xFFFFu) == 0xFFFFu || (vid & 0xFFFFu) == 0)
                continue;
            if ((vid & 0xFFFFu) != 0x8086u)
                continue;                    /* Intel only: PIIX3/PIIX4/ICH */
            cls = pci_cfg_r(bdf, 0x08);
            if (((cls >> 16) & 0xFFFFu) != 0x0101u)
                continue;                    /* not mass-storage/IDE */
            if (((cls >> 8) & 0xFFu) != 0x80u)
                continue;                    /* not PCI-IDE BMIF native */
            bar4 = pci_cfg_r(bdf, 0x20) & 0xFFF0u;
            if (bar4 < 0x10u || bar4 >= 0x10000u)
                continue;                    /* no BM I/O window */
            bm_base = (unsigned)bar4;
            {
                /* SeaBIOS leaves IDE bus-mastering disabled (it only
                   ever PIOs); QEMU's PIIX refuses BMIF start without
                   PCI COMMAND.BME. Enable BME+IOSE on this function. */
                unsigned long c = pci_cfg_r(bdf, 0x04);
                pci_cfg_w(bdf, 0x04, c | 0x05u);
            }
            return 1;
        }
    }
    return 0;
}

/* PRDT: one entry, 16-byte aligned physical (real mode: < 1 MiB) */
static unsigned char prdt_raw[1024 + 16];  /* BMIF PRDT base is 1K-granular */

static unsigned long prdt_phys(void)
{
    unsigned long lin = (unsigned long)FP_SEG((void __far *)prdt_raw) * 16UL
                      + FP_OFF((void __far *)prdt_raw);
    return (lin + 1023UL) & ~1023UL;   /* 1KB-aligned: BMIF reg granularity */
}

static int dma_xfer1(int wr, unsigned drive, unsigned long lba, unsigned n,
                     unsigned long sp);   /* forward decl */

/* One command per call: dma_xfer1 builds a multi-entry PRDT split at
   64 KiB physical boundaries (a PRD entry may not cross one), so the buffer
   may straddle a boundary at any (even) byte offset. */
static int dma_xfer(int wr, unsigned drive, unsigned long lba, unsigned n,
                    unsigned seg, unsigned off)
{
    return dma_xfer1(wr, drive, lba, n, (unsigned long)seg * 16UL + off);
}

static int dma_xfer1(int wr, unsigned drive, unsigned long lba, unsigned n,
                     unsigned long sp)
{
    /* Register semantics (ATA/ATAPI-4 + SFF-8038i, as QEMU hw/ide implements):
       - commands: 0xC8 READ DMA, 0xCA WRITE DMA (LBA28). NOT 0xC4/0xC6:
         those are READ MULTIPLE (PIO!) and SET MULTIPLE MODE.
       - BM command: bit0 start, bit3 direction (1 = device->memory, i.e.
         for READ). Direction is set while the engine is stopped.
       - BM status: bit0 ACTIVE (ro), bit1 ERROR (w1c), bit2 INTERRUPT (w1c),
         bits 5/6 drive DMA-capable (rw, preserve). */
    unsigned base = (drive & 2) ? 0x170u : 0x1F0u;
    unsigned ctl  = (drive & 2) ? 0x376u : 0x3F6u;
    unsigned long pp = prdt_phys();
    unsigned char dir = wr ? 0x00 : 0x08;
    unsigned long spins = 0;
    unsigned st, bs;

    if (lba + n > 0x0FFFFFFFUL || n == 0 || n > 127u)
        return -2;                       /* not DMA-able here: use PIO */
    if (sp & 1u)
        return -2;                       /* PRD base must be word-aligned */
    {
        unsigned long __far *q = (unsigned long __far *)
            MK_FP((unsigned)(pp >> 4), (unsigned)(pp & 0xF));
        unsigned long left = (unsigned long)n * 512UL, a = sp;
        unsigned e = 0;
        while (left) {
            unsigned long room = 0x10000UL - (a & 0xFFFFUL);
            unsigned long c = left < room ? left : room;
            left -= c;
            q[2 * e]     = a;
            q[2 * e + 1] = (c & 0xFFFFUL) | (left ? 0UL : 0x80000000UL);
            a += c; e++;                 /* count 0 encodes 64 KiB */
        }
    }

    st = inb_(base + 7);
    if (st & 0x88) { dma_fail_why = 1; return -1; }   /* BSY/DRQ left over */

    outb_(ctl, 0x00);  /* nIEN=0: INTRQ must reach the BMIF to set BM INT */
    outb_(bm_base + 0, dir);                           /* stop, set direction */
    outl_(bm_base + 4, pp);                            /* PRDT address */
    outb_(bm_base + 2, (inb_(bm_base + 2) & 0x60) | 0x06);  /* clear INT+ERR */

    outb_(base + 6, (unsigned char)(0xA0 | 0x40 | ((drive & 1) << 4) |
                                    ((lba >> 24) & 0x0F)));
    outb_(base + 2, (unsigned char)n);
    outb_(base + 3, (unsigned char)lba);
    outb_(base + 4, (unsigned char)(lba >> 8));
    outb_(base + 5, (unsigned char)(lba >> 16));
    outb_(base + 7, (unsigned char)(wr ? 0xCA : 0xC8));
    outb_(bm_base + 0, (unsigned char)(dir | 0x01));  /* start engine */

    /* Completion = BM INTERRUPT set (device raised INTRQ) or BM error. */
    for (;;) {
        bs = inb_(bm_base + 2);
        if (bs & 0x02) { dma_fail_why = 3; goto fail; }
        if (bs & 0x04) break;
        if (++spins > 40000000UL) { dma_fail_why = 4; goto fail; }
    }
    spins = 0;
    while ((st = inb_(base + 7)) & 0x80)
        if (++spins > 40000000UL) { dma_fail_why = 5; goto fail; }
    outb_(bm_base + 0, dir);                           /* stop engine */
    /* Success requires: no ERR/DRQ on the drive, engine no longer ACTIVE
       (PRD byte count fully consumed), INTERRUPT set. Anything else means
       the transfer did not move exactly n*512 bytes. */
    if (st & 0x09) { dma_fail_why = 6; goto fail; }
    if (bs & 0x01) {
        bs = inb_(bm_base + 2);
        if (bs & 0x01) { dma_fail_why = 7; goto fail; }
    }
    outb_(bm_base + 2, (bs & 0x60) | 0x06);
    return 0;
fail:
    outb_(bm_base + 0, dir);
    outb_(bm_base + 2, (inb_(bm_base + 2) & 0x60) | 0x06);
    return -1;
}

static void ide_int13_reset(unsigned drive)
{
    union REGS r;
    r.h.ah = 0x00; r.h.dl = (unsigned char)drive;
    int86(0x13, &r, &r);
}

void ide_force_edd(unsigned drive)   /* used by core retry hook */
{
    int di = (int)drive - 0x80;
    if (di >= 0 && di < 4 && ide_state[di] >= 0) {
        ide_state[di] = -1;
        ide_int13_reset(drive);
    }
}

static int xfer1_edd(int write, unsigned drive, unsigned long lba,
                     unsigned n, unsigned seg, unsigned off)
{
    union REGS r;
    struct SREGS s;
    segread(&s);
    if (has_lba_ext(drive)) {
        dap[0] = 0x10; dap[1] = 0;
        dap[2] = (unsigned char)n;        dap[3] = (unsigned char)(n >> 8);
        dap[4] = (unsigned char)off;      dap[5] = (unsigned char)(off >> 8);
        dap[6] = (unsigned char)seg;      dap[7] = (unsigned char)(seg >> 8);
        dap[8]  = (unsigned char)lba;         dap[9]  = (unsigned char)(lba >> 8);
        dap[10] = (unsigned char)(lba >> 16); dap[11] = (unsigned char)(lba >> 24);
        dap[12] = dap[13] = dap[14] = dap[15] = 0;
        s.ds   = FP_SEG((void __far *)dap);  /* DS:SI -> DAP */
        r.x.si = FP_OFF((void __far *)dap);
        r.x.ax = write ? 0x4300 : 0x4200;
        r.x.cx = 0;
        r.h.dl = (unsigned char)drive;
        int86x(0x13, &r, &r, &s);
        return r.x.cflag ? -1 : 0;
    } else {
        /* CHS: LBA -> C/H/S (buffer at ES:BX) */
        int idx = drv_idx(drive);
        unsigned long tmp, cyl;
        unsigned sect, head;
        get_chs(drive);
        sect = (unsigned)(lba % chs_spt[idx]) + 1u;
        tmp  = lba / chs_spt[idx];
        head = (unsigned)(tmp % chs_heads[idx]);
        cyl  = tmp / chs_heads[idx];
        if (cyl > 1023UL) return -1;         /* unreachable by CHS */
        r.h.ah = write ? 0x03 : 0x02;
        r.h.al = (unsigned char)n;
        r.h.ch = (unsigned char)cyl;
        r.h.cl = (unsigned char)(((cyl >> 2) & 0xC0) | (sect & 0x3F));
        r.h.dh = (unsigned char)head;
        r.h.dl = (unsigned char)drive;
        s.es   = seg;
        r.x.bx = off;
        int86x(0x13, &r, &r, &s);
        return r.x.cflag ? -1 : 0;
    }
}

/* Drive presence via INT13 AH=15 (disk change status) -- completely
 * harmless to every device.  This must gate the raw-taskfile probe:
 * poking ports for an ABSENT drive number hits whatever really sits on
 * that bus (an ATAPI CD-ROM hosting the running system, in practice),
 * and the probe can then "succeed" against it with catastrophic
 * results (DMA attempts + SRST reset storms against the CD). */
static int drive_present(unsigned drive)
{
    union REGS r;
    struct SREGS s;
    static unsigned char dcb;
    static signed char pres[4] = { -2, -2, -2, -2 };
    int di = (int)drive - 0x80;
    if (di < 0 || di >= 4)
        return 1;
    if (pres[di] >= 0)
        return pres[di];
    segread(&s);
    r.h.ah = 0x15;
    r.x.dx = drive;
    r.x.di = FP_OFF(&dcb);
    s.es = FP_SEG(&dcb);
    int86x(0x13, &r, &r, &s);
    pres[di] = r.x.cflag ? 0 : 1;
    return pres[di];
}

static int xfer1(int write, unsigned drive, unsigned long lba,
                 unsigned n, unsigned seg, unsigned off)
{
    int di = (int)drive - 0x80;
    /* Raw taskfile/DMA assumes INT13 drive number == legacy IDE slot
     * (drive&2 = bus).  Guards: drive_present() (INT13 AH=15) keeps us
     * from poking a port for an ABSENT drive number -- with an ATAPI CD
     * really on that bus, a bogus probe success led to DMA attempts,
     * timeout storms and SRST resets of the drive hosting the running
     * system (rz-usb option-2 crash, 2026-12-10); ide_probe itself
     * rejects ATAPI signatures, floating-bus zeros, and SRSTs the port
     * after any IDENTIFY read so no pending-command state can wedge
     * QEMU.  EDD availability is NOT a usable gate: SeaBIOS reports it
     * for every drive, and SeaBIOS per-sector PIO on IDE is ~30x
     * slower than this path. */
    if (di >= 0 && di < 4 && drive_present(drive)) {
        if (ide_state[di] == -2) {
            unsigned long tp = *(volatile unsigned __far *)MK_FP(0, 0x46C);
            ide_state[di] = (signed char)ide_probe(drive);
            if (rt_dbg_enabled()) {
                fprintf(stdout, "IDEPROBE %02X -> %d ticks=%lu\n", drive,
                        ide_state[di],
                        ((*(volatile unsigned __far *)MK_FP(0, 0x46C)) - tp) & 0xFFFFFFUL);
                fflush(stderr);
                fputs(ide_state[di] > 0 ? "\nIDE: direct taskfile mode\n"
                                         : "\nIDE: probe declined, EDD mode\n", stdout);
                fflush(stdout);
            }
        }
        if (ide_state[di] > 0) {
            if (dma_state == -2) {
                dma_state = dma_probe() ? 1 : 0;
                if (rt_dbg_enabled()) {
                    fputs(dma_state == 1 ? "\nDMA: MWDMA (Intel BMIF)\n"
                                         : "\nDMA: no Intel BMIF, PIO taskfile\n",
                          stdout);
                    fflush(stdout);
                }
            }
            if (dma_state == 1) {
                int dr = dma_xfer(write, drive, lba, n, seg, off);
                if (dr == 0)
                    return 0;
                if (dr == -2)
                    goto pio;            /* this xfer not DMA-able */
            }
            if (dma_state == 1) {
                unsigned ctlx = (drive & 2) ? 0x376u : 0x3F6u;
                unsigned base0 = (drive & 2) ? 0x170u : 0x1F0u;
                unsigned long k;
                dma_state = 0;           /* DMA anomaly: PIO from here on */
                { char b[48]; int o=0;
                  const char *s = "DMA: anomaly reason ";
                  while (*s) b[o++] = *s++;
                  b[o++] = (char)('0' + (dma_fail_why % 10));
                  b[o++] = '\n'; b[o] = 0;
                  if (rt_dbg_enabled()) fputs(b, stderr); }
                outb_(bm_base + 0, 0x00);
                outb_(bm_base + 2, (inb_(bm_base + 2) & 0x60) | 0x06);
                /* device soft reset: a failed/aborted DMA can leave the
                   drive mid-command; SRST (CTL bit2) is the ATA cure */
                outb_(ctlx, 0x04);
                for (k = 0; k < 200u; k++) inb_(base0 + 7);
                outb_(ctlx, 0x00);
                for (k = 0; k < 3000000UL && (inb_(base0 + 7) & 0x80); k++)
                    ;
                ide_int13_reset(drive);
                if (rt_dbg_enabled()) {
                    fputs("\nDMA: anomaly, PIO taskfile mode\n", stdout);
                    fflush(stdout);
                }
            }
          pio:
            if (ide_xfer(write, drive, lba, n, seg, off) == 0)
                return 0;
            ide_state[di] = -1;          /* anomaly: never try again */
            ide_int13_reset(drive);
            if (rt_dbg_enabled()) {
                fputs("\nIDE: anomaly, fell back to EDD\n", stdout);
                fflush(stdout);
            }
        }
    }
    return xfer1_edd(write, drive, lba, n, seg, off);
}

/* Split a multi-sector transfer so each INT 13h call stays within one 64 KiB
 * physical window and <=127 sectors. `buf` is a far pointer into conventional
 * memory (large model). Returns sectors transferred. */
static int d_block(int write, unsigned drive, unsigned long lba,
                   void *buf, unsigned nsect)
{
    unsigned long base = ((unsigned long)FP_SEG((void __far *)buf) << 4)
                       + (unsigned long)FP_OFF((void __far *)buf);
    unsigned done = 0;
    while (done < nsect) {
        unsigned long lin = base + (unsigned long)done * 512UL;
        unsigned seg = (unsigned)(lin >> 4);
        unsigned off = (unsigned)(lin & 0x0FUL);          /* minimal offset */
        unsigned room = (unsigned)((0x10000UL - (lin & 0xFFFFUL)) / 512UL);
        unsigned n = nsect - done;
        if (n > room && !(dma_state == 1 && ide_state[(drive - 0x80) & 3] > 0))
            n = room;                    /* INT13/EDD: don't cross 64 KiB  */
        if (n > 127u)  n = 127u;         /* INT 13h sector-count limit     */
        if (n == 0) { n = 1; }           /* safety (room is >=1 here)      */
        if (xfer1(write, drive, lba + done, n, seg, off) != 0)
            return (int)done;
        done += n;
    }
    return (int)done;
}

static int d_bread(unsigned drive, unsigned long lba, void *buf, unsigned nsect)
{ return d_block(0, drive, lba, buf, nsect); }
static int d_bwrite(unsigned drive, unsigned long lba, void *buf, unsigned nsect)
{ return d_block(1, drive, lba, buf, nsect); }

/* ------------------------------------------------------------------ */
/* File I/O (DOS INT 21h / MSCDEX via stdio) + UI                      */
/* ------------------------------------------------------------------ */

static void *d_fopen(const char *path)            { return (void *)fopen(path, "rb"); }
static unsigned d_fread(void *h, void *buf, unsigned len)
{ return (unsigned)fread(buf, 1, len, (FILE *)h); }
static void  d_fclose(void *h)                    { fclose((FILE *)h); }
static unsigned long d_fsize(void *h)
{
    FILE *f = (FILE *)h;
    long save = ftell(f);
    unsigned long sz;
    if (fseek(f, 0, SEEK_END) != 0) return 0;
    sz = (unsigned long)ftell(f);
    fseek(f, save, SEEK_SET);
    return sz;
}

/* current text attribute for print_ output; kept in sync with the BDA
 * (0040:0067) by d_attr. Default light gray on black. */
static unsigned char d_attr_cur = 0x07;

static void  d_print(const char *msg)
{
    /* Print through the normal DOS CON path (keeps the FreeDOS kernel's
     * cursor bookkeeping intact for child processes), then restamp the
     * attribute bytes of the touched screen rows when a non-default
     * color is active. SeaBIOS/FreeDOS give the app no reliable way to
     * write attributed characters directly (AH=0Eh ignores BL, AH=09h
     * does not advance the saved cursor, CON caches 0x07) -- patching
     * B8000 attributes after the fact is the only path all three honor.
     * Direct video writes are VGA-standard on the VAIO too. */
    unsigned char row0, row1, row;
    if (d_attr_cur == 0x07) {
        fputs(msg, stdout); fflush(stdout);
        return;
    }
    /* BDA cursor word at 0040:0050 is COLUMN:ROW (low byte = column,
     * high byte = row) -- read the ROW byte at 0x51. */
    row0 = *(volatile unsigned char __far *)MK_FP(0x0040, 0x0051);
    fputs(msg, stdout); fflush(stdout);
    row1 = *(volatile unsigned char __far *)MK_FP(0x0040, 0x0051);
    if (row1 < row0)                  /* scrolled: content moved up */
        row0 = (row1 > 0) ? row1 - 2 : 0;
    for (row = row0; row <= row1 && row < 25; row++) {
        unsigned col;
        for (col = 0; col < 80; col++) {
            unsigned o = (unsigned)row * 160u + (unsigned)col * 2u;
            volatile unsigned char __far *ch = MK_FP(0xB800, o);
            volatile unsigned char __far *at = MK_FP(0xB800, o + 1u);
            if (*ch != 0x20 && *ch != 0x00 && *at == 0x07)
                *at = d_attr_cur;
        }
    }
}
static int   d_getkey(void)                       { return getch(); }

/* CPU reset: far-jump to the unmasked reset vector FFFF:0000
 * (fetch resumes at F000:FFF0). Never returns on VGA-era+ hardware;
 * SeaBIOS and the VAIO's Phoenix BIOS both land in their boot path. */
static void d_reset(void)
{
    _asm {
        cli
        db 0EAh, 00h, 00h, 0FFh, 0FFh
    }
}

static unsigned long d_now_ms(void)
{
    /* BIOS tick counter at 0040:006C, ~18.2065 Hz (54.925 ms/tick). */
    unsigned long ticks = *(unsigned long __far *)MK_FP(0x0040, 0x006C);
    return ticks * 55UL;
}

static int d_spawn(const char *prog, const char *a1, const char *a2,
                   const char *a3, const char *a4)
{
    /* Real-mode child (INT 21h AH=4Bh via the Watcom runtime, P_WAIT).
     * MKENTFS.EXE is staged next to RESTORER.EXE on the CD, and the
     * user runs both from the CD's root, so cwd-relative lookup works. */
    return spawnl(P_WAIT, prog, prog, a1, a2, a3, a4, (char *)0);
}

/* Whole-disk sector count via EDD-only reads (AH=42h) binary-searching
 * past the end. AH=48h (get drive parameters) is deliberately NOT used:
 * this SeaBIOS returns CF=0 with an unpopulated DAP, and probing through
 * the normal d_block path would trip the direct-IDE anomaly detector and
 * permanently downgrade the restore to the slow path. */
static unsigned long d_dsize(unsigned drive)
{
    static unsigned char probe[512];
    static unsigned long cache[4];
    static signed char cached[4];
    unsigned seg = FP_SEG((void __far *)probe);
    unsigned off = FP_OFF((void __far *)probe);
    unsigned long lo, hi, mid;
    unsigned long t0 = *(volatile unsigned __far *)MK_FP(0, 0x46C);
    int nprobe = 0, nfail = 0;
    unsigned long rc;
    int di = (int)drive - 0x80;
    if (di >= 0 && di < 4 && cached[di])
        return cache[di];
    if (xfer1_edd(0, drive, 0, 1, seg, off) != 0) { rc = 0; goto out; }
    nprobe++;
    for (hi = 1024UL; hi < 0x80000000UL; hi *= 2) {
        nprobe++;
        if (xfer1_edd(0, drive, hi, 1, seg, off) != 0) { nfail++; break; }
    }
    lo = hi / 2;                              /* lo ok, hi past end */
    while (lo + 1 < hi) {
        mid = lo + (hi - lo) / 2;
        nprobe++;
        if (xfer1_edd(0, drive, mid, 1, seg, off) == 0) lo = mid;
        else { hi = mid; nfail++; }
    }
    rc = hi;
out:
    if (rt_dbg_enabled())
        fprintf(stdout, "DSIZE %02X probes=%d fails=%d ticks=%lu size=%lu\n",
                drive, nprobe, nfail,
                ((*(volatile unsigned __far *)MK_FP(0, 0x46C)) - t0) & 0xFFFFFFUL,
                rc);
    if (di >= 0 && di < 4) { cached[di] = 1; cache[di] = rc; }
    return rc;
}

/* BIOS text-mode clear screen (INT 10h AH=06h, white on black) */
static void d_clscr(void)
{
    union REGS r;
    r.h.ah = 0x06; r.h.al = 0x00; r.h.bh = 0x07;
    r.h.ch = 0x00; r.h.cl = 0x00; r.h.dh = 0x18; r.h.dl = 0x4F;
    int86(0x10, &r, &r);
    r.h.ah = 0x02; r.h.bh = 0x00; r.h.dh = 0x00; r.h.dl = 0x00;
    int86(0x10, &r, &r);
}

/* Redefine VGA text-mode font cells so the braille splash renders exactly.
 * INT 10h AX=1110h uploads font cells: ES:BP = table, CX = number of
 * characters, DX = first character, BL = block, BH = BYTES PER CELL (16;
 * SeaBIOS also feeds BH straight into set_character_height, so a wrong
 * BH here reshapes the whole display). Only the 48 contiguous splash
 * cells 0x80..0xAF are touched; the stock font elsewhere is untouched,
 * so no ROM fetch (AX=1130h, whose BH encoding SeaBIOS deviates on)
 * is needed. VGA/Phoenix/SeaBIOS all implement 1110h this way. */
static unsigned char vga_font[48 * 16];     /* cells 0x80..0xAF, 16 B each */
static int d_setfont(const unsigned char *pairs, int npairs)
{
    /* Unicode braille bit -> (row, col): dots 1-3 left column top-down,
     * 4-6 right column top-down, 7-8 bottom row. */
    static const unsigned char bit_rowcol[8][2] = {
        {0,0},{1,0},{2,0},{0,1},{1,1},{2,1},{3,0},{3,1}
    };
    int i;

    if (npairs > (int)(sizeof vga_font / 16))
        return -1;
    for (i = 0; i < npairs; i++) {
        unsigned code = pairs[2 * i];
        unsigned pat  = pairs[2 * i + 1];
        unsigned char *g;
        int b;
        if (code < 0x80 || code >= 0x80 + (unsigned)npairs)
            return -1;                    /* generator guarantees contiguity */
        g = vga_font + (code - 0x80) * 16;
        memset(g, 0, 16);
        for (b = 0; b < 8; b++)
            if (pat & (1u << b)) {
                unsigned row = bit_rowcol[b][0], col = bit_rowcol[b][1];
                unsigned y;
                for (y = 0; y < 3; y++)
                    g[row * 4 + y] |= (unsigned char)(0xE0u >> (col * 4));
            }
    }

    /* Watcom's union REGS has no bp member, so the 1110h upload (whose
     * table pointer lives in ES:BP on VGA/Phoenix/SeaBIOS) goes through
     * inline asm. ES:BP = table, CX = count, DX = first char,
     * BH = bytes/cell, BL = block. */
    {
        void __far *tbl = (void __far *)vga_font;
        _asm {
            push  bp
            mov   ax, 1110h
            mov   bx, 1000h
            mov   cx, WORD PTR npairs
            mov   dx, 0080h
            les   bp, DWORD PTR tbl
            int   10h
            pop   bp
        }
    }
    return 0;
}

/* Set the BIOS default text attribute (BDA 0040:0067): every console
 * write (INT 10h AH=0Eh via DOS) stamps it alongside the character, so
 * this colors all subsequent print_ output. 0x07 = light gray (default),
 * 0x0A = bright green, 0x0F = bright white. */
static void d_attr(unsigned char attr)
{
    d_attr_cur = attr;                      /* used as BL by d_print */
    *(volatile unsigned char __far *)MK_FP(0x0040, 0x0067) = attr;
}

/* chain-load: verify the disk's MBR is real bootstrap code, then do a
 * full CPU reset (FFFF:0000) and let the BIOS boot order pick it up.
 * We deliberately do NOT jump into the MBR in-place: the MBR assumes a
 * pristine BIOS state (stack at 0:7C00, its own IVT/BDA, INT16/INT19
 * semantics) and running it under live DOS corrupts COMMAND.COM at
 * 0x7C00 and cascades into Invalid Opcode crashes ("SVRP MBR: disk
 * read error" + FreeCOM death, reproduced 2026-12-10). The reset path
 * is the same one the completion prompt uses and is proven on SeaBIOS
 * and the VAIO Phoenix BIOS. */
static unsigned char d_bootrec[512];
static int d_boot(unsigned drive)
{
    int i;
    if (d_bread(drive, 0, d_bootrec, 1) != 1) return -1;
    if (d_bootrec[510] != 0x55 || d_bootrec[511] != 0xAA) return -1;
    /* signature alone is not enough: data disks carry MBRs with an empty
     * code area (partition table only) -- resetting to those just re-enters
     * the menu. Require at least one nonzero bootstrap instruction byte;
     * 440..445 is the disk-signature/unused area, NOT code (bdata.img has
     * a signature there and nothing else). */
    for (i = 0; i < 440 && !d_bootrec[i]; i++)
        ;
    if (i == 440) return -1;
    d_reset();
    return 0;   /* unreachable */
}

int main(int argc, char **argv)
{
    static const rt_api api = { d_fopen, d_fread, d_fclose,
                                d_bread, d_bwrite, d_print, d_getkey, d_now_ms,
                                d_fsize, d_spawn, d_dsize, d_clscr, d_boot,
                                d_setfont, d_attr, d_reset };
    int rc;
    if (getenv("RSTDEBUG")) {
        fputs("CP: main entered (real mode)\n", stdout); fflush(stdout);
    }
    rc = rt_main(argc, argv, &api);
    fflush(NULL);
    return rc;
}
