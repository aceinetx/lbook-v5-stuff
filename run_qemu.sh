#!/usr/bin/env bash
#
# Boot the extracted eReader V5 firmware userland under QEMU.
#
# Why this uses versatilepb instead of the firmware's own S3C2410 kernel:
#   QEMU does not ship an S3C2410/S3C2440 machine, and the firmware's
#   Linux 2.6.21.5-cfs-v19 kernel is built only for the device's custom
#   S3C24xx board (machine ID and S3C peripherals).  A machine ID check
#   fails immediately on every machine QEMU does provide.
#
#   So we boot a 2.6.26 Debian ARM926-versatile kernel (same ARMv5TEJ CPU
#   family as the target) and use the extracted firmware rofs as initramfs
#   root, with the extracted rootfs installed as an ext2 disk at /ext2fs.
#   The firmware's /root -> /ext2fs/root symlink, shell, libraries and
#   applications are then usable exactly as laid out by the vendor.
#
# Target specs approximated here:
#   CPU     Samsung ARM9 400 MHz -> QEMU ARM926EJ-S (clock rate not modeled)
#   SDRAM   32 MB                -> -m 32
#   Storage 128 MB firmware flash -> extracted rootfs ext2 image
#   OS      Linux 2.6            -> Debian 2.6.26 versatile kernel
#
# Not modeled by versatilepb: E Ink controller/800x600 8-bit greyscale
# display, buttons/touchscreen, 3.5mm audio, USB device controller,
# SDHC slot, NOR/NAND MTD partitions, battery/power management.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE="$ROOT/.qemu-cache"
EXTRACTED="$ROOT/extracted"
KERNEL_PKG="linux-image-2.6.26-2-versatile"
KERNEL_VER="2.6.26-2-versatile"
KERNEL_URL="http://archive.debian.org/debian/pool/main/l/linux-2.6/linux-image-2.6.26-2-versatile_2.6.26-29_armel.deb"
KDIR="$CACHE/k"
KERNEL="$KDIR/boot/vmlinuz-$KERNEL_VER"
MODROOT="$KDIR/lib/modules/$KERNEL_VER/kernel"
INITRAMFS="$CACHE/v5-initramfs.cpio.gz"
ROOTFS_IMG="$CACHE/v5-rootfs.ext2"
RAM_MB=32

usage() {
    cat <<'EOF'
Usage: ./run_qemu.sh [options]

With no options, boots the extracted firmware userland in QEMU system mode
(ARM926EJ-S, 32 MB RAM) and drops to a root shell on the serial console.

Options:
  --rebuild        Rebuild the cached initramfs and rootfs ext2 image.
  --user [cmd..]   Run firmware ARM binaries with qemu-arm user-mode
                   emulation instead of booting a full system. With no
                   command this starts a BusyBox shell in a bwrap sandbox.
  -h, --help       Show this help.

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

setup_kernel() {
    if [ -f "$KERNEL" ] && [ -d "$MODROOT" ]; then
        return
    fi

    need_cmd tar
    mkdir -p "$CACHE" "$KDIR"

    local deb="$CACHE/linux-image.deb"
    if [ ! -s "$deb" ]; then
        echo "[run_qemu] Fetching Debian 2.6.26 versatile ARM kernel package..."
        if command -v curl >/dev/null 2>&1; then
            curl -fL --retry 3 -o "$deb.part" "$KERNEL_URL"
        elif command -v wget >/dev/null 2>&1; then
            wget -O "$deb.part" "$KERNEL_URL"
        else
            die "need curl or wget to download $KERNEL_URL"
        fi
        mv "$deb.part" "$deb"
    fi

    echo "[run_qemu] Extracting kernel package..."
    if command -v dpkg-deb >/dev/null 2>&1; then
        dpkg-deb -x "$deb" "$KDIR"
    else
        need_cmd ar
        local tmp
        tmp="$(mktemp -d "$CACHE/.deb.XXXXXX")"
        (cd "$tmp" && ar x "$deb")
        local data
        data="$(find "$tmp" -maxdepth 1 -name 'data.tar.*' | head -n 1)"
        [ -n "$data" ] || { rm -rf "$tmp"; die "no data.tar.* in $deb"; }
        tar -xf "$data" -C "$KDIR"
        rm -rf "$tmp"
    fi

    [ -f "$KERNEL" ] && [ -d "$MODROOT" ] || die "kernel extraction failed"
}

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
        install -D "$MODROOT/$mod" "$stage/lib/modules/$KERNEL_VER/$mod"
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
INIT
    chmod +x "$stage/init"

    (cd "$stage" && find . -print0 | cpio --null -o --format=newc 2>/dev/null | gzip -1 > "$INITRAMFS")
    rm -rf "$stage"
}

build_rootfs_image() {
    echo "[run_qemu] Building ext2 image from extracted/rootfs..."
    local src_kb size_kb size_mb
    src_kb="$(du -sk "$EXTRACTED/rootfs" | awk '{print $1}')"
    size_kb=$((src_kb + 65536))  # 64 MB free-space padding for the guest
    size_mb=$(((size_kb + 1023) / 1024))
    rm -f "$ROOTFS_IMG"
    truncate -s "${size_mb}M" "$ROOTFS_IMG"
    mke2fs -q -F -t ext2 -b 4096 -d "$EXTRACTED/rootfs" -L V5ROOTFS "$ROOTFS_IMG"
}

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

MODE=system
REBUILD=0
USER_CMD=()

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
        *)
            die "unknown option: $1 (try --help)"
            ;;
    esac
done

require_extracted

if [ "$MODE" = user ]; then
    run_user_mode
fi

need_cmd qemu-system-arm
need_cmd cpio
need_cmd gzip
need_cmd truncate
need_cmd mke2fs

mkdir -p "$CACHE"
setup_kernel

if [ "$REBUILD" = 1 ] || [ ! -f "$INITRAMFS" ] || [ "$0" -nt "$INITRAMFS" ] ||
   { [ -f "$EXTRACTED/rofs_manifest.tsv" ] && [ "$EXTRACTED/rofs_manifest.tsv" -nt "$INITRAMFS" ]; } ||
   { [ -f "$EXTRACTED/userdata_manifest.tsv" ] && [ "$EXTRACTED/userdata_manifest.tsv" -nt "$INITRAMFS" ]; }; then
    build_initramfs
fi

if [ "$REBUILD" = 1 ] || [ ! -f "$ROOTFS_IMG" ] ||
   { [ -f "$EXTRACTED/rootfs_manifest.tsv" ] && [ "$EXTRACTED/rootfs_manifest.tsv" -nt "$ROOTFS_IMG" ]; }; then
    build_rootfs_image
fi

echo "[run_qemu] Starting QEMU (versatilepb, ARM926, ${RAM_MB} MB RAM)..."
exec qemu-system-arm \
    -M versatilepb \
    -cpu arm926 \
    -m "$RAM_MB" \
    -kernel "$KERNEL" \
    -initrd "$INITRAMFS" \
    -append "console=ttyAMA0,115200 rdinit=/init" \
    -drive "file=$ROOTFS_IMG,format=raw,if=scsi" \
    -nographic \
    -no-reboot
