# eReader V5 firmware extraction report

Source: `v5setup.bin` (133,169,152 bytes / 127 MB).
Script: `extract_v5.py` (Python 3 standard library only; no third-party tools required).
Log: `extraction.log`.
Output: `extracted/`.

## Firmware header

- Version: `JKV5:V5.0120110309`
- Vendor: `Nankai University and TianJin Jinke Corp`
- Data blocks: 126 (1 MB each)
- Per-block MD5s: all valid
- Header MD5: valid
- Unused flash blocks are 0xFF; no additional CramFS or hidden filesystem was found in the gaps.

## Partition layout

| Name | Flash offset | Size | Format / handling |
|---|---:|---:|---|
| header | `0x000000` | 1 MB allocated | 2,108-byte update header + block MD5 table, remainder 0xFF |
| kernel | `0x100000` | 2 MB | ARM zImage; gzip payload at `0x103224` -> `vmlinux` |
| rofs | `0x300000` | 3,239,936 B | vendor CramFS (read-only system) |
| unused | `0x617000` | ~ | 0xFF gap |
| rootfs | `0x900000` | 98,058,240 B | vendor CramFS (main userland) |
| unused | `0x6684000` | ~ | 0xFF gap |
| logo | `0x7C00000` | 1 MB | 2 x 600x800 8-bit greyscale raw images |
| userdata | `0x7D00000` | 2 MB | JFFS2 (only ~2 KB in use) |

Carved raw partitions are in `extracted/partitions/`:
`block0_header.bin`, `kernel.bin`, `rofs.bin`, `rootfs.bin`, `logo.bin`, `userdata.bin`.

## Formats

### Kernel and initramfs

- `extracted/kernel/vmlinux` is the decompressed kernel image (2,250,564 bytes):
  `Linux version 2.6.21.5-cfs-v19 (maoyk@celling) (gcc version 4.0.0) #1340 Thu Jan 20 16:26:37 CST 2011`, ARMv5.
  It is a raw kernel image rather than ELF, so `file` reports it as `data`.
- An embedded gzip initramfs sits at `vmlinux+0x13B80` (134 compressed bytes, 512-byte `newc` cpio).
  It contains only `/dev`, `/root` (empty) and the `/dev/console` char device; the device is recorded in the manifest but not created.
  Saved as `extracted/kernel/initramfs.cpio`, `initramfs.cpio.gz`, and extracted under `extracted/kernel/initramfs/`.

### Vendor CramFS (rofs and rootfs)

The images do not match the stock Linux CramFS inode layout, which is why stock tooling rejects them. `extract_v5.py` implements the on-disk format:

- 16-byte little-endian inode:
  - `+0` `u16 mode`
  - `+2` `u16 uid`
  - `+4` `u32 size` (full 32-bit file size; not the stock 24-bit size + gid)
  - `+8` `u8 gid`, `u8 namelen` (namelen is `(word>>8)&0x3f`), `u16 reserved`
  - `+12` `u32 offset` in 4-byte units
- Name follows the inode, padded to `namelen*4` bytes.
- Directory data is a contiguous run of child inodes between `offset` and `offset+size`.
- File block maps use 32-bit pointers with the standard `0x80000000` uncompressed and `0x40000000` direct-pointer flags; compressed blocks are zlib.
- Superblock magic `0x28cd3d45`, size, flags, CRC/edition/blocks/files fields; root inode is at `0x40`.

### Logo

The logo partition contains two raw 600x800 8-bit greyscale images, 480,000 bytes each, at partition offsets `0` and `0x75300`; the rest is 0xFF. Decoded output:

- `extracted/logo/logo0_600x800.png` — white-background boot splash ("eReader V5", book, coffee)
- `extracted/logo/logo1_600x800.png` — grey-background variant with "The End" book
- Also provided as `.pgm` and `.gray`; see `extracted/logo/manifest.txt`.

### Userdata JFFS2

20 JFFS2 nodes (including one cleanmarker) yield 9 files:

`cdma-connect`, `cdma-disconnect`, `cdma-options`, `chap-secrets` (mode 0600),
`chap-secrets-gprs` (0600), `gprs-connect`, `gprs-disconnect`, `gprs-options`, `profile`.

They are PPP/modem setup scripts and credentials/options for CDMA and GPRS. One file (`cdma-disconnect`) spans two inode nodes; extraction supports multi-node files and zlib/none/zero compression. Notes:
- `chap-secrets*` and `profile` are stored uncompressed; the rest use zlib.
- All files are in the JFFS2 root directory with uid/gid 0.

## Extraction results

| Area | Dirs | Regular files | Symlinks | Char devices | Disk size |
|---|---:|---:|---:|---:|---:|
| `extracted/rofs` | 39 | 125 | 307 | 6 (manifest only) | 6.7 MB |
| `extracted/rootfs` | 29 | 832 | 60 | - | 164.1 MB |
| `extracted/userdata` | - | 9 | - | - | 5 KB |
| `extracted/kernel/initramfs` | 2 | 0 | - | 1 (manifest only) | - |

Total regular extracted files: **966** (125 + 832 + 9), plus the decompressed kernel and two decoded logo images.

### File inventory (`extracted/file_inventory.tsv`)

Classified with `file` over all 966 regular files (approximate classes):

| Class | Count |
|---|---:|
| PNG images | 478 |
| ARM ELF binaries/libraries | 150 |
| Text/scripts/configs | 144 |
| PostScript/DSC text (mostly hyphenation dictionaries) | 71 |
| Fonts (TrueType/OpenType) | 52 |
| BMP/bitmap images | 24 |
| Data/other | 25 |
| GNU message catalogs (`.mo`) | 11 |
| Java archives (JAR) | 4 |
| Other (empty files, init configs, vim swap, gzip) | 7 |

The exact `file -b` output for every file is in `extracted/file_inventory.tsv`.

### Notable files

- `extracted/rofs/bin/busybox` — BusyBox 712,608 B (plus 307 symlink applets).
- `extracted/rootfs/root/` — main application directory (71 MB of fonts, 35 MB Adobe component, readers, daemons, media): 
  - `adobe` (35,991,344 B), `mplayer` (5,689,609 B), `Resource.irf` (4,958,208 B), `crengine/` (6.1 MB), `cr3_orig` (2,622,700 B), `bs`, `viewer_12`, `viewer_2009_03_30`, `viewer_2009_03_31`, `rarviewer`, `unzipviewer`, `mp3player`, `lockscreen`, `dpmd.time`, `nano-X.x.normal`, `vr3bk/`, `java/`, `res/`, `language/`, `etc/`.
  - Kernel modules: `epson.ko`, `g_file_storage.ko` (and dated variants).
  - `fonts/truetype/` and `fonts/newfont/` — 52 TTFs including `batang.ttf`, `simsun.ttf`, `msmincho.ttf`, `fzshk.ttf`, `PTS*.ttf`, `lBOOK*.ttf`.
  - Images under `extracted/rootfs/root/etc/images/`, `etc/images_cn/`, `crengine/skin/`, `res/pic4pic/` (`default_english.bmp`, `default_chinese.bmp`), `zl522038.bmp`, plus application resources.
- `extracted/rootfs/root/crengine/` — CR3 engine data; `extracted/rootfs/root/java/` — Java JARs.
- `extracted/rofs` — minimal system/initramfs-like tree: `bin`, `sbin`, `lib`, `etc`, `usr`, `dev`, `pm`, `share`, `var`, etc.
- Full listing of all paths and metadata (`mode`, `uid`, `gid`, inode offset, SHA-256, JFFS2 ino/compression): 
  `extracted/rofs_manifest.tsv`, `extracted/rootfs_manifest.tsv`, `extracted/userdata_manifest.tsv`, `extracted/kernel/initramfs_manifest.tsv`.

## Reproduce

```sh
cd /home/aceinet/Projects/v5-firmware
rm -rf extracted
python3 extract_v5.py
```

The script verifies header/block MD5s before extraction. Device nodes (rofs `/dev/*`, initramfs `/dev/console`) are listed in manifests only and are not created on the host. Symlinks are recreated with their original targets; many are absolute device paths (such as `/ext2fs/root` and `/mnt`) and therefore appear dangling on the host.
