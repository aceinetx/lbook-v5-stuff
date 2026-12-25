#!/usr/bin/env bash
#
# EXPERIMENTAL: Boot the extracted eReader V5 firmware using Qemu-Mini2440
# with S3C2440 emulation and the original firmware kernel.
#
# STATUS: NOT WORKING - The Qemu-Mini2440 fork has TCG (code translation)
# bugs that cause segfaults on modern systems. This fork is from ~2009-2010
# and hasn't been maintained. Use run_qemu.sh instead, which boots the
# firmware userland with a Debian versatile kernel.
#
# This script attempts to use the custom QEMU fork that supports the S3C2440
# SoC, with the goal of booting the original firmware kernel
# (Linux 2.6.21.5-cfs-v19) with the correct machine ID.
#
# Firmware kernel machine IDs (extracted from vmlinux):
#   - HANLIN_V5_1_5: 60016 (0xEA70)
#   - HANLIN_V5_1_3: 1685 (0x0695)
#
# The firmware kernel uses:
#   - Console: ttySAC0 (S3C serial port)
#   - Boot params: 0x30000100
#   - RAM: 32 MB at 0x30000000
#
# Hardware not modeled: E Ink controller, epaper driver, touchscreen,
# buttons, audio, USB gadget, actual MTD/NOR flash layout.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QEMU="$ROOT/Qemu-Mini2440/arm-softmmu/qemu-system-arm"
CACHE="$ROOT/.qemu-cache"
EXTRACTED="$ROOT/extracted"

# Original firmware kernel (zImage)
FIRMWARE_KERNEL="$EXTRACTED/partitions/kernel.bin"
# Decompressed kernel (alternative)
VMLINUX="$EXTRACTED/kernel/vmlinux"

INITRAMFS="$CACHE/v5-mini2440-initramfs.cpio.gz"
RAM_MB=32

usage() {
    cat <<'EOF'
Usage: ./run_qemu_mini2440.sh [options]

Boot the eReader V5 firmware with the modified Qemu-Mini2440 that supports
the S3C2440 SoC and the original firmware kernel.

Options:
  --rebuild        Rebuild the initramfs.
  --machtype TYPE  Set machine type: v5_1_5 (default), v5_1_3, or mini2440
  -h, --help       Show this help.

Environment variables:
  MINI2440_MACHTYPE  Alternative way to set machine type (v5_1_5, v5_1_3, mini2440)

System-mode shell tips:
  cd /root                 # extracted main application filesystem
  ls                       # fonts, viewer, adobe, nano-X, cr3, ...
  /bin/busybox --list      # available firmware BusyBox applets
  poweroff -f              # halt guest (press Ctrl-A x to quit QEMU)

Notes:
  * Uses the original firmware kernel (Linux 2.6.21.5-cfs-v19)
  * S3C2440 serial (ttySAC0) is used for console
  * Machine ID defaults to HANLIN_V5_1_5 (60016) for the firmware
EOF
}

die() {
    echo "run_qemu_mini2440.sh: $*" >&2
    exit 1
}

require_extracted() {
    [ -d "$EXTRACTED/rofs" ] && [ -d "$EXTRACTED/rootfs" ] || \
        die "missing extracted firmware; run 'python3 extract_v5.py' first"
    [ -f "$FIRMWARE_KERNEL" ] || \
        die "missing firmware kernel at $FIRMWARE_KERNEL"
}

need_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

build_initramfs() {
    echo "[run_qemu_mini2440] Building initramfs from extracted/rofs + userdata..."
    local stage="$CACHE/mini2440-initramfs-root"
    rm -rf "$stage"
    mkdir -p "$stage"
    cp -a "$EXTRACTED/rofs/." "$stage/"

    # Put the extracted JFFS2 userdata partition contents in /jffs2fs.
    if [ -d "$EXTRACTED/userdata" ]; then
        mkdir -p "$stage/jffs2fs"
        cp -a "$EXTRACTED/userdata/." "$stage/jffs2fs/"
    fi

    # Put the extracted rootfs in /ext2fs (the firmware expects /root -> /ext2fs/root)
    if [ -d "$EXTRACTED/rootfs" ]; then
        mkdir -p "$stage/ext2fs"
        cp -a "$EXTRACTED/rootfs/." "$stage/ext2fs/"
    fi

    # Create init script
    cat > "$stage/init" <<'INIT'
#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin

# Mount essential filesystems
/bin/mount -t proc proc /proc
/bin/mount -t sysfs sysfs /sys
/bin/mount -t tmpfs tmpfs /dev
mkdir -p /dev/pts /dev/input

# Create essential device nodes
mknod /dev/console c 5 1 2>/dev/null
mknod /dev/null    c 1 3 2>/dev/null
mknod /dev/zero    c 1 5 2>/dev/null
mknod /dev/tty     c 5 0 2>/dev/null
# S3C serial ports
mknod /dev/ttySAC0 c 204 64 2>/dev/null
mknod /dev/ttySAC1 c 204 65 2>/dev/null
mknod /dev/ttySAC2 c 204 66 2>/dev/null
# Framebuffer (placeholder - E Ink not fully emulated)
mknod /dev/fb0     c 29 0 2>/dev/null

# Set up console on S3C serial
exec </dev/ttySAC0 >/dev/ttySAC0 2>&1

echo "============================================================"
echo " eReader V5 firmware - Qemu-Mini2440 S3C2440 emulation"
echo " Kernel: Linux 2.6.21.5-cfs-v19 (original firmware)"
echo " Machine: HANLIN_V5 (S3C2440A based)"
echo " Console: ttySAC0 (S3C serial)"
echo " RAM: 32 MB"
echo "============================================================"
echo
echo "NOTE: This uses the original firmware kernel with S3C2440"
echo "      emulation. The E Ink display, touchscreen, buttons,"
echo "      and other device-specific hardware are not fully"
echo "      modeled by QEMU."
echo
echo "Extracted filesystems mounted:"
echo "  /          - rofs (read-only system)"
echo "  /ext2fs    - rootfs (main userland)"
echo "  /jffs2fs   - userdata (config/PPP scripts)"
echo "  /root      - symlink to /ext2fs/root"
echo "============================================================"
echo

# Run mdev if available
if [ -x /sbin/mdev ]; then
    echo /sbin/mdev > /proc/sys/kernel/hotplug 2>/dev/null
    /sbin/mdev -s 2>/dev/null
fi

mkdir -p /tmp /var/lock /var/run /var/log

echo "Firmware shell ready. Try: cd /root; ls"
echo "Quit QEMU with Ctrl-A x (or poweroff -f to halt)."
echo
exec /bin/sh -i
INIT
    chmod +x "$stage/init"

    (cd "$stage" && find . -print0 | cpio --null -o --format=newc 2>/dev/null | gzip -1 > "$INITRAMFS")
    rm -rf "$stage"
    echo "[run_qemu_mini2440] Initramfs created: $INITRAMFS"
}

REBUILD=0
MACHTYPE="${MINI2440_MACHTYPE:-v5_1_5}"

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
        --machtype)
            shift
            MACHTYPE="$1"
            shift
            ;;
        *)
            die "unknown option: $1 (try --help)"
            ;;
    esac
done

require_extracted

[ -x "$QEMU" ] || die "QEMU not found at $QEMU; build Qemu-Mini2440 first (cd Qemu-Mini2440 && make)"

need_cmd cpio
need_cmd gzip

mkdir -p "$CACHE"

if [ "$REBUILD" = 1 ] || [ ! -f "$INITRAMFS" ] || [ "$0" -nt "$INITRAMFS" ] ||
   { [ -f "$EXTRACTED/rofs_manifest.tsv" ] && [ "$EXTRACTED/rofs_manifest.tsv" -nt "$INITRAMFS" ]; } ||
   { [ -f "$EXTRACTED/userdata_manifest.tsv" ] && [ "$EXTRACTED/userdata_manifest.tsv" -nt "$INITRAMFS" ]; } ||
   { [ -f "$EXTRACTED/rootfs_manifest.tsv" ] && [ "$EXTRACTED/rootfs_manifest.tsv" -nt "$INITRAMFS" ]; }; then
    build_initramfs
fi

echo "[run_qemu_mini2440] Starting QEMU (mini2440, S3C2440, ${RAM_MB} MB RAM)..."
echo "[run_qemu_mini2440] Machine type: $MACHTYPE"
echo "[run_qemu_mini2440] Kernel: $FIRMWARE_KERNEL"
echo "[run_qemu_mini2440] Press Ctrl-A x to quit QEMU"
echo

# Export environment for QEMU mini2440 machine
export MINI2440_BOOT=kernel
export MINI2440_MACHTYPE="$MACHTYPE"

exec "$QEMU" \
    -M mini2440 \
    -m "$RAM_MB" \
    -kernel "$FIRMWARE_KERNEL" \
    -initrd "$INITRAMFS" \
    -append "console=ttySAC0,115200 init=/init mem=32M" \
    -serial stdio \
    -nographic \
    -no-reboot
