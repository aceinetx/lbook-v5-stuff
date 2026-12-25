#!/usr/bin/env python3
"""
Boot the extracted eReader V5 firmware userland under QEMU.

Why this uses versatilepb instead of the firmware's own S3C2410 kernel:
  QEMU does not ship an S3C2410/S3C2440 machine, and the firmware's
  Linux 2.6.21.5-cfs-v19 kernel is built only for the device's custom
  S3C24xx board (machine ID and S3C peripherals).  A machine ID check
  fails immediately on every machine QEMU does provide.

  So we boot a 2.6.26 Debian ARM926-versatile kernel (same ARMv5TEJ CPU
  family as the target) and use the extracted firmware rofs as initramfs
  root, with the extracted rootfs installed as an ext2 disk at /ext2fs.
  The firmware's /root -> /ext2fs/root symlink, shell, libraries and
  applications are then usable exactly as laid out by the vendor.

Target specs approximated here:
  CPU     Samsung ARM9 400 MHz -> QEMU ARM926EJ-S (clock rate not modeled)
  SDRAM   32 MB                -> -m 32
  Storage 128 MB firmware flash -> extracted rootfs ext2 image
  OS      Linux 2.6            -> Debian 2.6.26 versatile kernel

Not modeled by versatilepb: E Ink controller/800x600 8-bit greyscale
display, buttons/touchscreen, 3.5mm audio, USB device controller,
SDHC slot, NOR/NAND MTD partitions, battery/power management.
"""

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".qemu-cache"
EXTRACTED = ROOT / "extracted"
KERNEL_PKG = "linux-image-2.6.26-2-versatile"
KERNEL_VER = "2.6.26-2-versatile"
KERNEL_URL = "http://archive.debian.org/debian/pool/main/l/linux-2.6/linux-image-2.6.26-2-versatile_2.6.26-29_armel.deb"
KDIR = CACHE / "k"
KERNEL = KDIR / "boot" / f"vmlinuz-{KERNEL_VER}"
MODROOT = KDIR / "lib" / "modules" / KERNEL_VER / "kernel"
INITRAMFS = CACHE / "v5-initramfs.cpio.gz"
ROOTFS_IMG = CACHE / "v5-rootfs.ext2"
RAM_MB = 32

INIT_SCRIPT = r'''#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin

/bin/mount -t proc proc /proc
/bin/mount -t sysfs sysfs /sys
/bin/mount -t tmpfs tmpfs /dev
mkdir -p /dev/pts /dev/input /ext2fs

mknod /dev/console c 5 1 2>/dev/null
mknod /dev/null   c 1 3 2>/dev/null
mknod /dev/zero   c 1 5 2>/dev/null
mknod /dev/tty    c 5 0 2>/dev/null
mknod /dev/ttyAMA0 c 204 64 2>/dev/null
mknod /dev/sda    b 8 0 2>/dev/null
mknod /dev/fb0    c 29 0 2>/dev/null

exec </dev/ttyAMA0 >/dev/ttyAMA0 2>&1

echo "============================================================"
echo " eReader V5 firmware userland - QEMU ARM system emulation"
echo " CPU: ARM926EJ-S (target: Samsung ARM9 400 MHz)"
echo " RAM: 32 MB (target SDRAM)"
echo " Emulated board: ARM Versatile/PB (QEMU has no S3C2410/2440)"
echo " NOTE: E Ink/display, keys, audio, USB gadget and MTD/NOR"
echo "       hardware of the V5 are not modeled."
echo "============================================================"

M=/lib/modules/2.6.26-2-versatile
for m in \
    drivers/scsi/scsi_mod.ko \
    drivers/scsi/scsi_transport_spi.ko \
    drivers/scsi/sym53c8xx_2/sym53c8xx.ko \
    drivers/scsi/sd_mod.ko \
    fs/mbcache.ko \
    fs/ext2/ext2.ko
do
    insmod "$M/$m" || echo "init: failed to load $m"
done

# SCSI probing is asynchronous; wait for the rootfs disk to appear.
i=0
while [ ! -e /sys/block/sda ] && [ "$i" -lt 10 ]; do
    sleep 1
    i=$((i + 1))
done

if [ -x /sbin/mdev ]; then
    echo /sbin/mdev > /proc/sys/kernel/hotplug 2>/dev/null
    /sbin/mdev -s 2>/dev/null
fi

if mount -t ext2 /dev/sda /ext2fs; then
    echo "Mounted extracted firmware rootfs at /ext2fs (/root -> /ext2fs/root)"
else
    echo "WARNING: failed to mount /dev/sda at /ext2fs"
fi

mkdir -p /tmp /var/lock /var/run /var/log
echo "Firmware shell ready. Try: cd /root; ls"
echo "Quit QEMU with Ctrl-A x (or poweroff -f to halt the guest)."
echo
exec /bin/sh -i
'''


def die(msg: str) -> None:
    print(f"run_qemu.py: {msg}", file=sys.stderr)
    sys.exit(1)


def require_extracted() -> None:
    if not (EXTRACTED / "rofs").is_dir() or not (EXTRACTED / "rootfs").is_dir():
        die("missing extracted firmware; run 'python3 extract_v5.py' first")


def need_cmd(cmd: str) -> str:
    path = shutil.which(cmd)
    if path is None:
        die(f"required command not found: {cmd}")
    return path


def setup_kernel() -> None:
    if KERNEL.is_file() and MODROOT.is_dir():
        return

    CACHE.mkdir(parents=True, exist_ok=True)
    KDIR.mkdir(parents=True, exist_ok=True)

    deb = CACHE / "linux-image.deb"
    if not deb.is_file() or deb.stat().st_size == 0:
        print("[run_qemu] Fetching Debian 2.6.26 versatile ARM kernel package...")
        deb_part = deb.with_suffix(".deb.part")

        curl = shutil.which("curl")
        wget = shutil.which("wget")

        if curl:
            subprocess.run([curl, "-fL", "--retry", "3", "-o", str(deb_part), KERNEL_URL], check=True)
        elif wget:
            subprocess.run([wget, "-O", str(deb_part), KERNEL_URL], check=True)
        else:
            die(f"need curl or wget to download {KERNEL_URL}")

        deb_part.rename(deb)

    print("[run_qemu] Extracting kernel package...")
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        subprocess.run([dpkg_deb, "-x", str(deb), str(KDIR)], check=True)
    else:
        need_cmd("ar")
        with tempfile.TemporaryDirectory(dir=CACHE, prefix=".deb.") as tmpdir:
            tmppath = Path(tmpdir)
            subprocess.run(["ar", "x", str(deb)], cwd=tmppath, check=True)

            data_files = list(tmppath.glob("data.tar.*"))
            if not data_files:
                die(f"no data.tar.* in {deb}")
            data = data_files[0]

            with tarfile.open(data, "r:*") as tf:
                tf.extractall(KDIR)

    if not KERNEL.is_file() or not MODROOT.is_dir():
        die("kernel extraction failed")


def copytree_contents(src: Path, dst: Path) -> None:
    """Copy contents of src directory into dst, preserving symlinks."""
    for item in src.iterdir():
        dest_item = dst / item.name
        if item.is_symlink():
            linkto = os.readlink(item)
            if dest_item.exists() or dest_item.is_symlink():
                dest_item.unlink()
            os.symlink(linkto, dest_item)
        elif item.is_dir():
            dest_item.mkdir(exist_ok=True)
            copytree_contents(item, dest_item)
        else:
            shutil.copy2(item, dest_item, follow_symlinks=False)


def build_initramfs() -> None:
    print("[run_qemu] Building initramfs from extracted/rofs + userdata + modules...")
    stage = CACHE / "initramfs-root"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    # Copy rofs contents
    copytree_contents(EXTRACTED / "rofs", stage)

    # Copy userdata to /jffs2fs
    userdata = EXTRACTED / "userdata"
    if userdata.is_dir():
        jffs2fs = stage / "jffs2fs"
        jffs2fs.mkdir(exist_ok=True)
        copytree_contents(userdata, jffs2fs)

    # Copy required kernel modules
    modules = [
        "drivers/scsi/scsi_mod.ko",
        "drivers/scsi/scsi_transport_spi.ko",
        "drivers/scsi/sym53c8xx_2/sym53c8xx.ko",
        "drivers/scsi/sd_mod.ko",
        "fs/mbcache.ko",
        "fs/ext2/ext2.ko",
    ]

    for mod in modules:
        src = MODROOT / mod
        dst = stage / "lib" / "modules" / KERNEL_VER / mod
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # Write init script
    init_path = stage / "init"
    init_path.write_text(INIT_SCRIPT)
    init_path.chmod(0o755)

    # Create cpio archive
    need_cmd("cpio")
    cpio_proc = subprocess.Popen(
        ["cpio", "--null", "-o", "--format=newc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=stage,
    )

    # Collect all files
    files = []
    for root, dirs, filenames in os.walk(stage):
        relroot = Path(root).relative_to(stage)
        if relroot != Path("."):
            files.append(str(relroot))
        for f in filenames:
            files.append(str(relroot / f))
        for d in dirs:
            pass  # directories handled via relroot

    # Actually walk again to get proper order (files after directories)
    file_list = []
    for root, dirs, filenames in os.walk(stage):
        relroot = Path(root).relative_to(stage)
        file_list.append("." if relroot == Path(".") else f"./{relroot}")
        for d in dirs:
            file_list.append(f"./{relroot / d}" if relroot != Path(".") else f"./{d}")
        for f in filenames:
            file_list.append(f"./{relroot / f}" if relroot != Path(".") else f"./{f}")

    # Remove duplicates while preserving order
    seen = set()
    unique_files = []
    for f in file_list:
        if f not in seen:
            seen.add(f)
            unique_files.append(f)

    input_data = "\0".join(unique_files).encode() + b"\0"
    cpio_out, _ = cpio_proc.communicate(input_data)

    with gzip.open(INITRAMFS, "wb", compresslevel=1) as gz:
        gz.write(cpio_out)

    shutil.rmtree(stage)


def build_rootfs_image() -> None:
    print("[run_qemu] Building ext2 image from extracted/rootfs...")
    need_cmd("truncate")
    need_cmd("mke2fs")

    # Calculate size
    rootfs = EXTRACTED / "rootfs"
    total_size = sum(f.stat().st_size for f in rootfs.rglob("*") if f.is_file())
    src_kb = total_size // 1024
    size_kb = src_kb + 65536  # 64 MB free-space padding
    size_mb = (size_kb + 1023) // 1024

    if ROOTFS_IMG.exists():
        ROOTFS_IMG.unlink()

    subprocess.run(["truncate", "-s", f"{size_mb}M", str(ROOTFS_IMG)], check=True)
    subprocess.run(
        ["mke2fs", "-q", "-F", "-t", "ext2", "-b", "4096", "-d", str(rootfs), "-L", "V5ROOTFS", str(ROOTFS_IMG)],
        check=True,
    )


def run_user_mode(user_cmd: list[str]) -> None:
    need_cmd("qemu-arm")

    has_bwrap = False
    bwrap = shutil.which("bwrap")
    qemu_arm_static = shutil.which("qemu-arm-static")
    binfmt_path = Path("/proc/sys/fs/binfmt_misc/qemu-arm")

    if bwrap and qemu_arm_static and binfmt_path.is_file():
        try:
            if binfmt_path.read_text().strip().startswith("enabled"):
                has_bwrap = True
        except (OSError, PermissionError):
            pass

    if has_bwrap:
        args = [
            bwrap,
            "--ro-bind", str(EXTRACTED / "rofs"), "/",
            "--ro-bind", str(EXTRACTED / "rootfs"), "/ext2fs",
            "--ro-bind", str(EXTRACTED / "userdata"), "/jffs2fs",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--tmpfs", "/var",
            "--setenv", "PATH", "/bin:/sbin:/usr/bin:/usr/sbin",
            "--setenv", "LC_ALL", "C",
            "--setenv", "HOME", "/root",
            "--chdir", "/",
        ]
        print("[run_qemu] qemu-arm user mode (bwrap sandbox, rofs=/ rootfs=/ext2fs)")
        if not user_cmd:
            os.execvp(bwrap, args + ["/bin/busybox", "sh", "-i"])
        else:
            os.execvp(bwrap, args + user_cmd)

    if not user_cmd:
        die("--user shell needs bwrap plus binfmt_misc qemu-arm; pass a command instead")

    print("[run_qemu] qemu-arm user mode (direct, QEMU_LD_PREFIX=extracted/rofs)")
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["QEMU_LD_PREFIX"] = str(EXTRACTED / "rofs")
    os.execvpe("qemu-arm", ["qemu-arm"] + user_cmd, env)


def needs_rebuild(target: Path, sources: list[Path], script_path: Path) -> bool:
    """Check if target needs to be rebuilt based on source modification times."""
    if not target.is_file():
        return True

    target_mtime = target.stat().st_mtime

    # Check if script itself is newer
    if script_path.stat().st_mtime > target_mtime:
        return True

    # Check source files
    for src in sources:
        if src.is_file() and src.stat().st_mtime > target_mtime:
            return True

    return False


def run_system_mode(rebuild: bool, gui: bool) -> None:
    need_cmd("qemu-system-arm")
    need_cmd("cpio")
    need_cmd("gzip")
    need_cmd("truncate")
    need_cmd("mke2fs")

    CACHE.mkdir(parents=True, exist_ok=True)
    setup_kernel()

    script_path = Path(__file__).resolve()

    # Check if initramfs needs rebuild
    initramfs_sources = [
        EXTRACTED / "rofs_manifest.tsv",
        EXTRACTED / "userdata_manifest.tsv",
    ]
    if rebuild or needs_rebuild(INITRAMFS, initramfs_sources, script_path):
        build_initramfs()

    # Check if rootfs image needs rebuild
    rootfs_sources = [
        EXTRACTED / "rootfs_manifest.tsv",
    ]
    if rebuild or needs_rebuild(ROOTFS_IMG, rootfs_sources, script_path):
        build_rootfs_image()

    print(f"[run_qemu] Starting QEMU (versatilepb, ARM926, {RAM_MB} MB RAM)...")

    qemu_args = [
        "qemu-system-arm",
        "-M", "versatilepb",
        "-cpu", "arm926",
        "-m", str(RAM_MB),
        "-kernel", str(KERNEL),
        "-initrd", str(INITRAMFS),
        "-append", "console=ttyAMA0,115200 rdinit=/init",
        "-drive", f"file={ROOTFS_IMG},format=raw,if=scsi",
        "-no-reboot",
    ]

    if gui:
        # Run with GUI (default QEMU display)
        print("[run_qemu] Running with GUI display...")
    else:
        # Run without GUI (serial console only)
        qemu_args.append("-nographic")

    print(qemu_args)
    os.execvp("qemu-system-arm", qemu_args)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Boot the extracted eReader V5 firmware userland under QEMU.",
        epilog="""
System-mode shell tips:
  cd /root                 # extracted main application filesystem
  ls                       # fonts, viewer, adobe, nano-X, cr3, ...
  /bin/busybox --list      # available firmware BusyBox applets
  poweroff -f              # halt guest (press Ctrl-A x to quit QEMU)

Notes:
  * The original S3C2410/2440 firmware kernel cannot run on mainline QEMU
    (no S3C24xx machine exists), so a Debian 2.6.26 versatile ARM kernel
    is used with the extracted firmware filesystems.
  * Hardware-specific firmware drivers/daemons (E Ink framebuffer, keys,
    audio, USB gadget, MTD/NOR flash) are not emulated by versatilepb.
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild the cached initramfs and rootfs ext2 image.",
    )
    parser.add_argument(
        "--user",
        nargs="*",
        metavar="CMD",
        help="Run firmware ARM binaries with qemu-arm user-mode emulation instead of "
             "booting a full system. With no command this starts a BusyBox shell in a "
             "bwrap sandbox.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Run QEMU with a graphical display window instead of serial console only.",
    )

    args = parser.parse_args()

    require_extracted()

    if args.user is not None:
        run_user_mode(args.user)
    else:
        run_system_mode(args.rebuild, args.gui)


if __name__ == "__main__":
    main()
