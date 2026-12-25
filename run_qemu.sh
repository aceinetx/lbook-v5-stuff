#!/usr/bin/env bash
#
# Boot the extracted eReader V5 firmware kernel and userland under the
# Qemu-Mini2440 fork (S3C2440-capable QEMU) instead of the Debian
# versatilepb kernel.
#
# The original S3C24xx firmware kernel (Linux 2.6.21.5-cfs-v19) is built
# only for the device's custom S3C24xx board.  The Qemu-Mini2440 fork
# provides an S3C2440 machine that can boot this kernel with ATAGs.
#
# The firmware userland (rofs, rootfs, userdata) is made accessible via
# MTD partitions carved from a NAND image (-mtdblock).
#
# Target specs:
#   CPU     Samsung S3C2416 ARM926EJ-S -> QEMU ARM926EJ-S
#   SDRAM   64 MB                -> -m 64
#   Storage 128 MB firmware NAND    -> -mtdblock /tmp/v5_nand.bin
#   OS      Linux 2.6.21.5-cfs-v19 -> original extracted kernel
#
# Partition layout (mtdblock):
#   mtdblock0 = boot (not mounted)
#   mtdblock1 = BASEFS (unused by default)
#   mtdblock2 = ROOTFS  -> /  cramfs, mounted by kernel root=
#   mtdblock3 = LOGO   (unused by default)
#   mtdblock4 = not used
#   mtdblock5 = USERDATA -> /jffs2fs, fstab mounts here

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXTRACTED="$ROOT/extracted"
V5_NAND="/tmp/v5_nand.bin"
QEMU="$ROOT/Qemu-Mini2440/arm-softmmu/qemu-system-arm"

usage() {
    cat <<'EOF'
Usage: ./run_qemu.sh [options]

With no options, boots the extracted firmware kernel and userland
under Qemu-Mini2440 (S3C2440) and drops to a root shell on the
serial console.

Options:
  --rebuild        Rebuild the MTD partition layout from extracted files.
  --user [cmd..]   Run firmware ARM binaries with qemu-arm user-mode
                   emulation instead of booting a full system.  With no
                   command this starts a BusyBox shell in a bwrap sandbox.
  -h, --help       Show this help.

System-mode tips:
  cd /root                 # extracted main application filesystem
  ls                       # fonts, viewer, adobe, nano-X, cr3, ...
  /bin/busybox --list      # available firmware BusyBox applets
  poweroff -f              # halt guest (press Ctrl-A x to quit QEMU)
EOF
}

die() {
    echo "run_qemu.sh: $*" >&2
    exit 1
}

require_extracted() {
    [ -d "$EXTRACTED/rofs" ] && [ -d "$EXTRACTED/rootfs" ] || \
        die "missing extracted firmware; run 'python3 extract_v5.py' first"
}

need_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

# ------------------------------------------------------------------
# Build a 128 MB NAND image with the V5 partition layout from the
# extracted partition files.  The layout matches what the firmware
# kernel expects:
#   KERNEL at 0x200000, BASEFS at 0x400000, ROOTFS at 0xA00000,
#   LOGO at 0x7D00000, USERDATA at 0x7E00000
# ------------------------------------------------------------------
build_nand_image() {
    echo "[run_qemu] Building V5 NAND image from extracted partitions..."

    # Start with a 128 MB image filled with 0xFF
    dd if=/dev/zero of="$V5_NAND" bs=1M count=128 2>/dev/null
    # Fill with 0xFF so "unused" NAND sectors are erased
    dd if=/dev/zero of=/dev/null bs=1M count=128 2>/dev/null
    # Use python to fill with 0xFF
    python3 -c "
import os
p = '$V5_NAND'
if not os.path.exists(p):
    open(p, 'wb').truncate(128*1024*1024)
with open(p, 'r+b') as f:
    chunk = b'\xff' * (1024*1024)
    for i in range(128):
        f.seek(i * 1024 * 1024)
        f.write(chunk)
"

    # Carve the firmware partitions into the NAND image
    python3 - <<'PY'
import struct, os

p = os.environ.get('V5_NAND', '/tmp/v5_nand.bin')
base = 0x0
assert os.path.exists(p), f"NAND image not found: {p}"

def put(path, off):
    data = open(path, 'rb').read()
    with open(p, 'r+b') as f:
        f.seek(off)
        f.write(data)
    print(f"  {path} -> offset {hex(off)} ({len(data)} bytes)")

put('extracted/partitions/kernel.bin',   0x200000)   # zImage
put('extracted/partitions/rofs.bin',     0x400000)   # vendor CramFS
put('extracted/partitions/rootfs.bin',   0xa00000) # main userland CramFS
put('extracted/partitions/logo.bin',     0x7d00000) # logo
put('extracted/partitions/userdata.bin', 0x7e00000) # JFFS2 userdata
PY
}

# ------------------------------------------------------------------
# Build the initramfs for --user mode (unchanged from original, but
# we keep it so the function exists if someone wants to fall back).
# ------------------------------------------------------------------
build_initramfs() {
    echo "[run_qemu] Building initramfs from extracted/rofs + userdata + modules..."
    local stage="$CACHE/initramfs-root"
    rm -rf "$stage"
    mkdir -p "$stage"
    cp -a "$EXTRACTED/rofs/." "$stage/"

    # Put the extracted JFFS2 userdata partition contents in /jffs2fs.
    if [ -d "$EXTRACTED/userdata" ]; then
        mkdir -p "$stage/jffs2fs"
        cp -a "$EXTRACTED/userdata/." "$stage/jffs2fs/"
    fi

    local mod
    for mod in \
        drivers/scsi/scsi_mod.ko \
        drivers/scsi/scsi_transport_spi.ko \
        drivers/scsi/sym53c8xx_2/sym53c8xx.ko \
        drivers/scsi/sd_mod.ko \
        fs/mbcache.ko \
        fs/ext2/ext2.ko
    do
        install -D "$MODROOT/$mod" "$stage/lib/modules/$KERNEL_VER/$mod" 2>/dev/null || true
    done

    cat > "$stage/init" <<'INIT'
#!/bin/sh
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
echo " Emulated board: S3C2440 (Qemu-Mini2440 fork)"
echo " NOTE: E Ink/display, keys, audio, USB gadget and MTD/NOR"
echo "       hardware of the V5 are not fully modeled."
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
INIT
    chmod +x "$stage/init"

    (cd "$stage" && find . -print0 | cpio --null -o --format=newc 2>/dev/null | gzip -1 > "$INITRAMFS")
    rm -rf "$stage"
}

# ------------------------------------------------------------------
# Build the ext2 rootfs image from extracted/rootfs (kept for --user
# mode fallback).
# ------------------------------------------------------------------
build_rootfs_image() {
    echo "[run_qemu] Building ext2 image from extracted/rootfs..."
    local src_kb size_kb size_mb
    src_kb="$(du -sk "$EXTRACTED/rootfs" | awk '{print $1}')"
    size_kb=$((src_kb + 65536))  # 64 MB free-space padding
    size_mb=$(((size_kb + 1023) / 1024))
    rm -f "$ROOTFS_IMG"
    truncate -s "${size_mb}M" "$ROOTFS_IMG"
    mke2fs -q -F -t ext2 -b 4096 -d "$EXTRACTED/rootfs" -L V5ROOTFS "$ROOTFS_IMG"
}

# ------------------------------------------------------------------
# qemu-arm user-mode helper (unchanged from original)
# ------------------------------------------------------------------
run_user_mode() {
    need_cmd qemu-arm
    local has_bwrap=0
    if command -v bwrap >/dev/null 2>&1 && command -v qemu-arm-static >/dev/null 2>&1 &&
       [ -r /proc/sys/fs/binfmt_misc/qemu-arm ] &&
       grep -q '^enabled$' /proc/sys/fs/binfmt_misc/qemu-arm; then
        has_bwrap=1
    fi

    if [ "$has_bwrap" = 1 ]; then
        local args=(
            --ro-bind "$EXTRACTED/rofs" /
            --ro-bind "$EXTRACTED/rootfs" /ext2fs
            --ro-bind "$EXTRACTED/userdata" /jffs2fs
            --proc /proc
            --dev /dev
            --tmpfs /tmp
            --tmpfs /var
            --setenv PATH /bin:/sbin:/usr/bin:/usr/sbin
            --setenv LC_ALL C
            --setenv HOME /root
            --chdir /
        )
        echo "[run_qemu] qemu-arm user mode (bwrap sandbox, rofs=/ rootfs=/ext2fs)"
        if [ "${#USER_CMD[@]}" -eq 0 ]; then
            exec bwrap "${args[@]}" /bin/busybox sh -i
        else
            exec bwrap "${args[@]}" "${USER_CMD[@]}"
        fi
    fi

    if [ "${#USER_CMD[@]}" -eq 0 ]; then
        die "--user shell needs bwrap plus binfmt_misc qemu-arm; pass a command instead"
    fi
    echo "[run_qemu] qemu-arm user mode (direct, QEMU_LD_PREFIX=extracted/rofs)"
    exec env LC_ALL=C QEMU_LD_PREFIX="$EXTRACTED/rofs" qemu-arm "${USER_CMD[@]}"
}

# ------------------------------------------------------------------
# Parse options
# ------------------------------------------------------------------
MODE=system
REBUILD=0
USER_CMD=()

MTD_BLOCK=""
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        --rebuild)
            REBUILD=1
            shift
            ;;
        --user)
            MODE=user
            shift
            USER_CMD=("$@")
            break
            ;;
        -mtdblock)
            MTD_BLOCK="$2"
            shift 2
            ;;
        *)
            die "unknown option: $1 (try --help)"
            ;;
    esac
done

require_extracted

if [ "$MODE" = user ]; then
    run_user_mode
fi

# ------------------------------------------------------------------
# System-mode: build NAND image if needed, then boot with Qemu-Mini2440
# ------------------------------------------------------------------
mkdir -p "$ROOT"

if [ "$REBUILD" = 1 ] || [ ! -f "$V5_NAND" ] ||
   { [ -f "$EXTRACTED/rofs_manifest.tsv" ] && [ "$EXTRACTED/rofs_manifest.tsv" -nt "$V5_NAND" ]; } ||
   { [ -f "$EXTRACTED/userdata_manifest.tsv" ] && [ "$EXTRACTED/userdata_manifest.tsv" -nt "$V5_NAND" ]; }; then
    build_nand_image
fi

echo "[run_qemu] Starting QEMU (mini2440, S3C2416, 64 MB RAM, NAND boot)..."
NAND_OPTION=""
if [ -n "$MTD_BLOCK" ]; then
    NAND_OPTION="-mtdblock $MTD_BLOCK"
fi

exec "$QEMU" \
    -M mini2440 \
    -m 64 \
    -kernel "$EXTRACTED/partitions/kernel.bin" \
    -append "console=ttySAC0 mem=64M root=/dev/mtdblock2 rootfstype=cramfs init=/linuxrc" \
    $NAND_OPTION \
    -serial "file:/tmp/ser_$(date +%s).txt" \
    -monitor stdio \
    -no-reboot