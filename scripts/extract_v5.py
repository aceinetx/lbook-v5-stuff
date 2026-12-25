#!/usr/bin/env python3
"""
Extract the contents of the LBook/Hanlin V5 firmware (v5setup.bin, 128 MB layout)
including the vendor-patched CramFS images (16-byte inodes, namelen at bits 8..13
of the third inode word, 32-bit offset in the fourth word, offset in 4-byte units).

No third-party cramfs tools are required.
"""
import hashlib
import os
import struct
import sys
import zlib
from collections import defaultdict
from pathlib import Path

FW_PATH = Path(__file__).resolve().parent / "v5setup.bin"
OUT = Path(__file__).resolve().parent / "extracted"

# 128 MB flash layout for the Hanlin/LBook V5 (1 MB blocks)
LAYOUT = [
    ("kernel",      0x100000, 0x200000),
    ("rofs",        0x300000, 0x617000 - 0x300000),
    ("rootfs",      0x900000, 0x6684000 - 0x900000),
    ("logo",        0x7C00000, 0x100000),
    ("userdata",    0x7D00000, 0x200000),
]


def md5(b):
    return hashlib.md5(b).hexdigest()


def verify_header(fw):
    version = fw[0:32].split(b"\0")[0].decode("ascii", "replace")
    vendor = fw[32:72].split(b"\0")[0].decode("ascii", "replace")
    data_blocks = struct.unpack_from("<I", fw, 72)[0]
    print(f"header version={version!r} vendor={vendor!r} data_blocks={data_blocks}")
    ok = True
    for i in range(1, data_blocks + 1):
        block = fw[i * 0x100000:(i + 1) * 0x100000]
        got = hashlib.md5(block).digest()
        want = fw[76 + (i - 1) * 16:76 + i * 16]
        if got != want:
            ok = False
            print(f"  md5 MISMATCH block {i}")
    # sums[data_blocks] = md5(version+vendor+data_blocks+sums[0..data_blocks-1])
    end = 76 + data_blocks * 16
    tail_ok = hashlib.md5(fw[0:end]).digest() == fw[end:end + 16]
    print(f"  block md5s ok={ok} header md5 ok={tail_ok}")
    if not tail_ok:
        print(f"  header md5 got={hashlib.md5(fw[0:end]).hexdigest()} want={fw[end:end+16].hex()}")
    return version, vendor, data_blocks


# ---------------------------------------------------------------------------
# Vendor CramFS reader
# ---------------------------------------------------------------------------
# On-disk inode (16 bytes, little endian):
#   u16 mode; u16 uid;                       [+0]
#   u32 size;                                [+4]   (full 32-bit size in the vendor format)
#   u8  gid; u8 namelen; u16 reserved;       [+8]   (hi byte of size word is NOT gid;
#                                                    files >16MB exist, e.g. 36MB adobe,
#                                                    17.5MB fzshk.ttf; treating it as gid
#                                                    yields a wrong block count and fails)
#   u32 offset_words;                        [+12]  (offset in 4-byte units)
# Name follows the inode, padded to namelen*4 bytes.
#
# The stock Linux cramfs inode is only 12 bytes with namelen in bits 0..5 and
# offset in bits 6..31 of the third word; that is why every stock tool rejects
# these images ("bad root offset").  Here the third word is only ever
# (namelen << 8) | x0 and the offset lives in a separate fourth word.

CRAMFS_MAGIC = 0x28cd3d45


class CramfsError(Exception):
    pass


def cramfs_extract(img, outdir, image_base=0):
    """Extract a vendor CramFS image (bytes) into outdir."""
    if struct.unpack_from("<I", img, 0)[0] != CRAMFS_MAGIC:
        raise CramfsError("bad magic")
    size, flags = struct.unpack_from("<II", img, 4)
    crc, edition, blocks, nfiles = struct.unpack_from("<IIII", img, 32)
    print(f"CramFS @ {image_base:#x}: size={size:#x} flags={flags:#x} blocks={blocks} files={nfiles}")

    def read_inode(off):
        mode, uid, sz_gid, x, offw = struct.unpack_from("<HHIII", img, off)
        namelen = (x >> 8) & 0x3F
        return {
            "off": off,
            "mode": mode,
            "uid": uid,
            "size": sz_gid,
            "gid": x & 0xFF,
            "x0": x & 0xFF,
            "x2": x >> 16,
            "namelen": namelen,
            "offset": offw * 4,
        }

    def read_name(ino):
        ln = ino["namelen"] * 4
        raw = img[ino["off"] + 16:ino["off"] + 16 + ln]
        if len(raw) != ln:
            raise CramfsError(f"truncated name at {ino['off']:#x}")
        return raw.split(b"\0")[0], 16 + ln

    def read_data(ino):
        fsize = ino["size"]
        if fsize == 0:
            return b""
        nb = (fsize + 4095) // 4096
        off = ino["offset"]
        if off + 4 * nb > size:
            raise CramfsError(f"block table out of range at {off:#x}")
        ptrs = struct.unpack_from("<%dI" % nb, img, off)
        start = off + 4 * nb
        out = bytearray()
        for p in ptrs:
            flags_b = p & 0xC0000000
            end = p & 0x3FFFFFFF
            if end < start or end > size:
                raise CramfsError(f"bad block pointer {p:#x} for inode {ino['off']:#x}")
            raw = img[start:end]
            if flags_b & 0x80000000:          # CRAMFS_BLK_FLAG_UNCOMPRESSED
                out += raw
            elif flags_b & 0x40000000:        # CRAMFS_BLK_FLAG_DIRECT_PTR
                out += img[end:end + 4096]
            elif end == start:                # hole
                out += b"\0" * 4096
            else:
                try:
                    out += zlib.decompress(raw)
                except zlib.error as e:
                    raise CramfsError(
                        f"zlib fail inode={ino['off']:#x} block={start:#x}..{end:#x} "
                        f"flags={flags_b:#x} first={raw[:8].hex()}: {e}")
            start = end
        if len(out) != fsize:
            raise CramfsError("inode %#x: decompressed %d != size %d" % (ino["off"], len(out), fsize))
        return bytes(out)

    outdir.mkdir(parents=True, exist_ok=True)
    manifest = []
    devices = []
    dirs_to_chmod = []
    seen = set()

    def walk(off, path, name, is_root=False):
        if off in seen:
            raise CramfsError(f"inode cycle at {off:#x}")
        seen.add(off)
        ino = read_inode(off)
        pos = path
        mode = ino["mode"]
        ftype = mode & 0xF000
        flag = ino["x0"]
        if is_root:
            nm = b""
        else:
            nm, _ = read_name(ino)
            if not nm or b"/" in nm or nm in (b".", b".."):
                raise CramfsError(f"bad name {nm!r} at {off:#x}")
        if ftype == 0x4000:  # directory
            outdir_pos = outdir / Path(*path.parts) if path != Path(".") else outdir
            outdir_pos.mkdir(parents=True, exist_ok=True)
            manifest.append((str(path), "dir", ino["size"], oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off), flag))
            dirs_to_chmod.append((outdir_pos, mode & 0o7777))
            # children are stored contiguously in [offset, offset+size)
            cpos = ino["offset"]
            cend = ino["offset"] + ino["size"]
            if cend > size:
                raise CramfsError(f"dir data out of range: {path}")
            while cpos < cend:
                cin = read_inode(cpos)
                cnm, cesz = read_name(cin)
                if not cnm or b"/" in cnm or cnm in (b".", b".."):
                    raise CramfsError(f"bad child name {cnm!r} at {cpos:#x} in {path}")
                try:
                    cname = cnm.decode("utf-8")
                except UnicodeDecodeError:
                    cname = cnm.decode("latin-1")
                walk(cpos, path / cname, cname)
                cpos += cesz
            if cpos != cend:
                raise CramfsError(f"directory end mismatch in {path}")
        elif ftype == 0x8000:  # regular file
            try:
                data = read_data(ino)
            except CramfsError as e:
                raise CramfsError(f"{path}: {e}")
            target = outdir / Path(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
            os.chmod(target, mode & 0o7777)
            manifest.append((str(path), "file", len(data), oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off), flag))
        elif ftype == 0xA000:  # symlink
            data = read_data(ino)
            try:
                target_str = data.decode("utf-8")
            except UnicodeDecodeError:
                target_str = data.decode("latin-1")
            link = outdir / Path(*path.parts)
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(target_str, link)
            manifest.append((str(path), "symlink", len(data), oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off), flag, target_str))
        elif ftype in (0x2000, 0x6000):  # char/block device
            kind = "char" if ftype == 0x2000 else "block"
            rdev = ino["size"]
            major = (rdev >> 8) & 0xFF
            minor = rdev & 0xFF
            devices.append((str(path), kind, major, minor, oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off)))
            manifest.append((str(path), kind + "-dev", 0, oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off), flag, f"{major}:{minor}"))
        elif ftype == 0x1000:  # fifo
            target = outdir / Path(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(target, mode & 0o7777)
            manifest.append((str(path), "fifo", 0, oct(mode & 0o7777), ino["uid"], ino["gid"], hex(off), flag))
        else:
            raise CramfsError(f"unsupported mode {mode:#o} at {off:#x}")

    walk(0x40, Path("."), "", is_root=True)
    # apply directory permissions last (deepest first) so read-only dirs don't block writes
    for p, m in sorted(dirs_to_chmod, key=lambda t: len(t[0].parts), reverse=True):
        os.chmod(p, m)
    os.chmod(outdir, 0o755)
    return manifest, devices, nfiles


def write_manifest(path, manifest, devices):
    with open(path, "w") as fh:
        fh.write("path\ttype\tsize\tmode\tuid\tgid\tinode_off\tx0\textra\n")
        for row in manifest:
            fh.write("\t".join(str(x) for x in row) + "\n")
    if devices:
        with open(path.with_suffix(".devices.txt"), "w") as fh:
            fh.write("device nodes (cannot be created without root):\n")
            for d in devices:
                fh.write("%s %s %d:%d mode=%s uid=%d gid=%d off=%s\n" % d)


def parse_cpio_newc(data, what="cpio"):
    """Parse a newc (070701) cpio archive held in a bytes object."""
    entries = []
    off = 0
    while off + 110 <= len(data):
        hdr = data[off:off + 110]
        if hdr[:6] != b"070701":
            break
        try:
            vals = [int(hdr[6 + i * 8:6 + (i + 1) * 8], 16) for i in range(13)]
        except ValueError:
            raise ValueError(f"{what}: bad cpio header at {off:#x}")
        (ino, mode, uid, gid, nlink, mtime, filesize, devmajor, devminor,
         rdevmajor, rdevminor, namesize, check) = vals
        if namesize == 0:
            raise ValueError(f"{what}: zero namesize at {off:#x}")
        name = data[off + 110:off + 110 + namesize - 1].split(b"\0")[0]
        off = (off + 110 + namesize + 3) & ~3
        payload = data[off:off + filesize]
        if len(payload) != filesize:
            raise ValueError(f"{what}: truncated payload for {name!r}")
        off = (off + filesize + 3) & ~3
        entries.append({
            "name": name, "mode": mode, "uid": uid, "gid": gid,
            "filesize": filesize, "rdevmajor": rdevmajor,
            "rdevminor": rdevminor, "data": payload,
        })
        if name == b"TRAILER!!!":
            break
    return entries, off


def extract_cpio_newc(data, outdir, manifest_path, what="initramfs"):
    entries, end = parse_cpio_newc(data, what)
    if not entries or entries[-1]["name"] != b"TRAILER!!!":
        raise ValueError(f"{what}: missing TRAILER!!! entry")
    outdir.mkdir(parents=True, exist_ok=True)
    manifest = []
    devices = []
    dir_modes = []
    for e in entries:
        name = e["name"]
        if name == b"TRAILER!!!":
            continue
        stripped = name.lstrip(b"/")
        parts = stripped.split(b"/") if stripped else []
        if not parts or any(p in (b"", b".", b"..") for p in parts):
            raise ValueError(f"{what}: unsafe path {name!r}")
        rel = Path(*[p.decode("utf-8", "replace") for p in parts])
        target = outdir / rel
        mode = e["mode"]
        ftype = mode & 0o170000
        if ftype == 0o040000:
            target.mkdir(parents=True, exist_ok=True)
            dir_modes.append((target, mode & 0o7777))
            manifest.append((str(rel), "dir", 0, oct(mode & 0o7777), e["uid"],
                             e["gid"], "", ""))
        elif ftype == 0o100000:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(e["data"])
            os.chmod(target, mode & 0o7777)
            manifest.append((str(rel), "file", len(e["data"]), oct(mode & 0o7777),
                             e["uid"], e["gid"], "", ""))
        elif ftype == 0o120000:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            link = e["data"].decode("utf-8", "replace")
            os.symlink(link, target)
            manifest.append((str(rel), "symlink", len(e["data"]), oct(mode & 0o7777),
                             e["uid"], e["gid"], "", link))
        elif ftype in (0o020000, 0o060000):
            kind = "char" if ftype == 0o020000 else "block"
            devices.append((str(rel), kind, e["rdevmajor"], e["rdevminor"],
                            oct(mode & 0o7777)))
            manifest.append((str(rel), kind + "-dev", 0, oct(mode & 0o7777),
                             e["uid"], e["gid"], f"{e['rdevmajor']}:{e['rdevminor']}", ""))
        else:
            manifest.append((str(rel), "other", e["filesize"], oct(mode & 0o7777),
                             e["uid"], e["gid"], "", ""))
    for p, m in sorted(dir_modes, key=lambda t: len(t[0].parts), reverse=True):
        os.chmod(p, m)
    with open(manifest_path, "w") as fh:
        fh.write("path\ttype\tsize\tmode\tuid\tgid\textra\ttarget\n")
        for row in manifest:
            fh.write("\t".join(str(x) for x in row) + "\n")
    return manifest, devices, end


def jffs2_extract(data, outdir, manifest_path):
    """Extract regular files from a JFFS2 image (normal + multi-node inodes)."""
    nodes = []
    off = 0
    while off + 12 <= len(data):
        magic, nodetype, totlen, hdr_crc = struct.unpack_from("<HHII", data, off)
        if magic != 0x1985 or totlen < 12 or off + totlen > len(data):
            off += 1
            continue
        nodes.append((off, nodetype, totlen))
        off += totlen
    print(f"JFFS2: {len(nodes)} nodes")

    dirents = {}
    inodes = defaultdict(list)
    for off, nodetype, totlen in nodes:
        p = off + 12
        if nodetype == 0xE001:  # JFFS2_NODETYPE_DIRENT
            if totlen < 12 + 28:
                continue
            pino, ver, ino, mctime, nsize, typ, unused, node_crc, name_crc = \
                struct.unpack_from("<IIIIBBHII", data, p)
            if nsize > totlen - 12 - 28:
                continue
            name = data[p + 28:p + 28 + nsize].split(b"\0")[0]
            key = (pino, ino)
            if key not in dirents or ver >= dirents[key][0]:
                dirents[key] = (ver, name, typ)
        elif nodetype == 0xE002:  # JFFS2_NODETYPE_INODE
            if totlen < 12 + 56:
                continue
            (ino, ver, mode, uid, gid, isize, atime, mtime, ctime, doff,
             csize, dsize, compr, usercompr, flags, data_crc, node_crc) = \
                struct.unpack_from("<IIIHHIIIIIIIBBHII", data, p)
            if csize > totlen - 12 - 56:
                continue
            inodes[ino].append({
                "ver": ver, "mode": mode, "uid": uid, "gid": gid,
                "isize": isize, "offset": doff, "dsize": dsize,
                "compr": compr, "data": data[p + 56:p + 56 + csize],
            })

    by_ino = {ino: (pino, name) for (pino, ino), (ver, name, typ) in dirents.items()}

    def path_of(ino, depth=0):
        if ino == 1:
            return Path(".")
        if ino not in by_ino or depth > 32:
            return Path(f"ino_{ino}")
        pino, name = by_ino[ino]
        nm = name.decode("utf-8", "replace")
        if nm in ("", ".", "..") or "/" in nm or "\0" in nm:
            nm = f"ino_{ino}"
        return path_of(pino, depth + 1) / nm

    outdir.mkdir(parents=True, exist_ok=True)
    manifest = []
    for ino, lst in sorted(inodes.items()):
        lst.sort(key=lambda n: (n["ver"], n["offset"]))
        final = lst[-1]
        size = final["isize"]
        buf = bytearray()
        compressions = set()
        for n in lst:
            compr = n["compr"]
            compressions.add(compr)
            if compr in (0, 4):  # none / copy
                d = n["data"]
            elif compr == 1:  # zero
                d = b"\0" * n["dsize"]
            elif compr == 6:  # zlib
                try:
                    d = zlib.decompress(n["data"])
                except zlib.error as e:
                    raise ValueError(f"JFFS2 ino {ino} ver {n['ver']}: zlib: {e}")
            else:
                raise ValueError(f"JFFS2 ino {ino}: unsupported compression {compr}")
            if len(d) != n["dsize"]:
                raise ValueError(f"JFFS2 ino {ino}: decompressed {len(d)} != dsize {n['dsize']}")
            if n["offset"] > len(buf):
                buf.extend(b"\0" * (n["offset"] - len(buf)))
            end = n["offset"] + len(d)
            if end > len(buf):
                buf.extend(b"\0" * (end - len(buf)))
            buf[n["offset"]:end] = d
        if len(buf) < size:
            buf.extend(b"\0" * (size - len(buf)))
        content = bytes(buf[:size])
        rel = path_of(ino)
        target = outdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        os.chmod(target, final["mode"] & 0o7777)
        manifest.append((str(rel), "file", len(content), oct(final["mode"] & 0o7777),
                         final["uid"], final["gid"], str(ino),
                         ",".join(str(c) for c in sorted(compressions)),
                         hashlib.sha256(content).hexdigest()))
    with open(manifest_path, "w") as fh:
        fh.write("path\ttype\tsize\tmode\tuid\tgid\tjffs2_ino\tcompr\tsha256\n")
        for row in manifest:
            fh.write("\t".join(str(x) for x in row) + "\n")
    print(f"JFFS2: extracted {len(manifest)} files to {outdir}")
    return manifest


def write_png_gray(path, data, width, height):
    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload +
                struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + data[y * width:(y + 1) * width] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
                 chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def extract_logo(logo, outdir):
    """The logo partition holds two raw 600x800 8-bit greyscale images."""
    width, height = 600, 800
    img_size = width * height
    outdir.mkdir(parents=True, exist_ok=True)
    with open(outdir / "manifest.txt", "w") as mf:
        mf.write("file\toffset\twidth\theight\tformat\tsize\n")
        for i in range(2):
            seg = logo[i * img_size:(i + 1) * img_size]
            if len(seg) != img_size:
                raise ValueError(f"logo image {i}: truncated")
            stem = f"logo{i}_{width}x{height}"
            (outdir / (stem + ".gray")).write_bytes(seg)
            (outdir / (stem + ".pgm")).write_bytes(
                f"P5\n{width} {height}\n255\n".encode("ascii") + seg)
            write_png_gray(outdir / (stem + ".png"), seg, width, height)
            mf.write(f"{stem}\t{hex(i * img_size)}\t{width}\t{height}\t"
                     f"8-bit greyscale raw\t{img_size}\n")
    print(f"logo: wrote 2 x {width}x{height} 8-bit greyscale images to {outdir}")


def gunzip_at(data, offset, what):
    dobj = zlib.decompressobj(31)
    out = dobj.decompress(data[offset:])
    out += dobj.flush()
    if not dobj.eof:
        raise RuntimeError(f"{what}: truncated gzip stream")
    consumed = len(data) - offset - len(dobj.unused_data)
    print(f"{what}: at {offset:#x}, compressed {consumed} bytes -> {len(out)} bytes")
    return out, consumed, dobj.unused_data


def main():
    fw = FW_PATH.read_bytes()
    print(f"firmware: {len(fw)} bytes ({len(fw)/0x100000:.1f} MB)")
    verify_header(fw)

    OUT.mkdir(exist_ok=True)
    (OUT / "partitions").mkdir(exist_ok=True)

    # ---- carve header and partitions ----
    (OUT / "partitions" / "block0_header.bin").write_bytes(fw[0:0x100000])
    for name, off, ln in LAYOUT:
        (OUT / "partitions" / f"{name}.bin").write_bytes(fw[off:off + ln])
        print(f"carved {name}: {off:#x}..{off+ln:#x} ({ln} bytes)")

    # ---- CramFS images ----
    reports = {}
    for name in ("rofs", "rootfs"):
        off, ln = next((o, l) for n, o, l in LAYOUT if n == name)
        img = fw[off:off + ln]
        d = OUT / name
        manifest, devices, nfiles = cramfs_extract(img, d, image_base=off)
        write_manifest(OUT / f"{name}_manifest.tsv", manifest, devices)
        counts = {}
        for row in manifest:
            counts[row[1]] = counts.get(row[1], 0) + 1
        print(f"  extracted {name}: {counts} (superblock says {nfiles} files)")
        reports[name] = counts
        if devices:
            print(f"  {name} device nodes (not created, listed in manifest):")
            for drow in devices:
                print("   ", drow)

    # ---- kernel: gzip at 0x103224 inside the kernel partition ----
    kdir = OUT / "kernel"
    kdir.mkdir(exist_ok=True)
    try:
        vmlinux, consumed, rest = gunzip_at(fw, 0x103224, "zImage gzip")
        (kdir / "vmlinux").write_bytes(vmlinux)
        print(f"wrote {kdir/'vmlinux'} ({len(vmlinux)} bytes)")
    except Exception as e:
        print("kernel decompress failed:", e)
        vmlinux = None

    # ---- initramfs inside vmlinux: find the gzip stream that yields a cpio ----
    if vmlinux:
        found = False
        pos = 0
        while True:
            pos = vmlinux.find(b"\x1f\x8b\x08", pos)
            if pos < 0:
                break
            try:
                initcpio, consumed, rest = gunzip_at(vmlinux, pos, "initramfs gzip")
            except Exception:
                pos += 3
                continue
            if initcpio[:6] == b"070701":
                (kdir / "initramfs.cpio").write_bytes(initcpio)
                (kdir / "initramfs.cpio.gz").write_bytes(vmlinux[pos:pos + consumed])
                idir = kdir / "initramfs"
                manifest, devices, end = extract_cpio_newc(
                    initcpio, idir, kdir / "initramfs_manifest.tsv", "initramfs")
                counts = {}
                for row in manifest:
                    counts[row[1]] = counts.get(row[1], 0) + 1
                print(f"initramfs: extracted {counts} from cpio at vmlinux+{pos:#x}"
                      f" ({consumed} compressed -> {len(initcpio)} bytes, end +{end:#x})")
                for drow in devices:
                    print(f"  initramfs device (not created, manifest only): {drow}")
                found = True
                break
            pos += 3
        if not found:
            print("initramfs: no gzip-compressed cpio found")

    # ---- logo partition: two raw 600x800 8-bit greyscale images ----
    loff, llen = next((o, l) for n, o, l in LAYOUT if n == "logo")
    logo = fw[loff:loff + llen]
    nz = [i for i, b in enumerate(logo) if b != 0xFF]
    if nz:
        print(f"logo partition: non-0xFF extent {nz[0]:#x}..{nz[-1]+1:#x} ({nz[-1]+1-nz[0]} bytes)")
    extract_logo(logo, OUT / "logo")

    # ---- userdata JFFS2 ----
    uoff, ulen = next((o, l) for n, o, l in LAYOUT if n == "userdata")
    jffs2_extract(fw[uoff:uoff + ulen], OUT / "userdata",
                  OUT / "userdata_manifest.tsv")

    print("\nDone.")


if __name__ == "__main__":
    main()
