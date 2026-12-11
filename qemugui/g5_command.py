"""Build the QEMU argv for a G5 Machine and render it as run.command /
run.bat.

Pure: no Tk, no filesystem access beyond string handling. See
``qemugui/g5_model.py`` for the machine facts each choice rests on.
"""

from __future__ import annotations

import os

from . import paths
from .paths import (qopt, split_extra_args, group_options, bat_quote, drive_format,
                    SUDO_KEEPALIVE)  # re-exported
from . import g5_model as model
from . import usbhost
from .g5_model import Machine

HEADER_NOTE = f"Written by {paths.APP_NAME}. Do not edit."

AUDIO_DEFAULT = paths.AUDIO_DEFAULT

PC_BIOS_DIR = "pc-bios"
GPU_SLOT = "bus=pci.0,addr=0x10"
ONBOARD_AUDIODEV = "snd0"
USB_AUDIODEV = "usb"
CD_AUDIODEV = "cdaudio"


def _path(p: str, base: str, platform: str) -> str:
    return paths.join_path(base, p, platform)


def nic_option(net) -> str:
    """model=sungem is the K2 GMAC, made explicit."""
    if net.mode == "none":
        return "none"
    tail = f"model=sungem,mac={net.mac}"
    if net.mode == "user":
        fwd = "".join(f",hostfwd={r.proto}::{r.host_port}-:{r.guest_port}"
                      for r in net.hostfwd if not r.empty)
        return f"user,{tail}{fwd}"
    if net.mode in ("vmnet-bridged", "tap"):
        return f"{net.mode},ifname={qopt(net.ifname)},{tail}"
    if net.mode in ("vmnet-shared", "vmnet-host"):
        return f"{net.mode},{tail}"
    raise ValueError(f"unknown network mode {net.mode!r}")


def needs_sudo(m: Machine, platform: str = paths.HOST_PLATFORM) -> bool:
    """vmnet, host forward ports below 1024, and QEMU's usb-host, which takes a device from macOS only as
    root."""
    usb = platform == "darwin" and bool(m.usb_host_devices)
    return paths.sudo_applies(m.network.needs_sudo or m.network.low_host_port or usb, platform)


def _has_cd(m: Machine) -> bool:
    return any(d and d.file and d.kind == "cdrom" for d in m.drives)


def cd_audiodev_id(m: Machine, extra: list[str]) -> str:
    """The usb-audio backend when one is added, else a backend of its own."""
    return USB_AUDIODEV if _usb_audio_added(m, extra) else CD_AUDIODEV


def _usb_audio_added(m: Machine, extra: list[str]) -> bool:
    return m.usb_audio and not any(t.split(",")[0] == "usb-audio" for t in extra)


NINEP_FSDEV = "hostshare"
# a PCI-X slot: on the HyperTransport bus the card gets no interrupt
NINEP_SLOT = "bus=pcix1,addr=0x2"


def ninep_args(m: Machine) -> list[str]:
    """The shared folder as a Mac OS X volume; the guest needs osx9p."""
    folder = os.path.expanduser(m.share.folder.strip())
    return ["-fsdev", f"local,id={NINEP_FSDEV},path={qopt(folder)},"
                      "security_model=none,macos_compat=on",
            "-device", f"virtio-9p-pci,{NINEP_SLOT},fsdev={NINEP_FSDEV},"
                       f"mount_tag={qopt(m.share.volume_name.strip())}"]


def prom_env_tokens(m: Machine) -> list[str]:
    pe = m.prom_env
    out = ["-prom-env", f"auto-boot?={'true' if pe.auto_boot else 'false'}"]
    if pe.boot_device.strip():
        out += ["-prom-env", f"boot-device={pe.boot_device.strip()}"]
    if pe.boot_args.strip():
        out += ["-prom-env", f"boot-args={pe.boot_args.strip()}"]
    return out


def gpu_option(gpu: model.Gpu, qemu_dir: str, platform: str) -> str:
    if gpu.model == "rv100":
        parts = ["ati-vga,model=rv100", GPU_SLOT, f"agp={'on' if gpu.agp else 'off'}"]
    else:
        parts = ["ati-radeon9800", GPU_SLOT, f"gl={gpu.gl}"]
    if gpu.raster_threads:
        parts.append(f"raster-threads={int(gpu.raster_threads)}")
    if gpu.async_engine != "auto":
        parts.append(f"async-engine={gpu.async_engine}")
    if gpu.romfile:
        parts.append(f"romfile={qopt(_path(gpu.romfile, qemu_dir, platform))}")
    return ",".join(parts)


def drive_tokens(m: Machine, machine_dir: str, platform: str) -> list[str]:
    out: list[str] = []
    for i, d in enumerate(m.drives):
        if d is None or not d.file:
            continue
        host = d.kind == "cdrom" and paths.is_host_drive(d.file)
        fmt = "raw" if host else drive_format(d.format, d.file, machine_dir)
        spec = (paths.host_drive_option(d.file, platform) if host else
                f"file={qopt(_path(d.file, machine_dir, platform))},format={fmt}")
        if model.is_sata(i):
            port = model.SATA_SLOTS.index(i)
            snap = ",snapshot=on" if fmt == "dmg" else ""
            out += ["-drive", f"{spec},if=none,id=sata{port}{snap}",
                    "-device", f"ide-hd,bus=sata.{port},drive=sata{port}"]
        elif d.kind == "cdrom":
            tail = ",readonly=on" if fmt == "dmg" else ""
            out += ["-drive", f"{spec},media=cdrom,index={model.ata_index(m, i)}{tail}"]
        else:
            snap = ",snapshot=on" if fmt == "dmg" else ""
            out += ["-drive", f"{spec},media=disk,index={model.ata_index(m, i)}{snap}"]
    return out


def build_argv(m: Machine, qemu_dir: str, machine_dir: str,
               platform: str = paths.HOST_PLATFORM, owned=None) -> list[str]:
    """The complete argv, first token = absolute path of the QEMU binary.
    *owned*: on Windows, the ids of the devices QEMU owns now (on WinUSB);
    only those of the ticked devices are passed through, none without it."""
    qd = qemu_dir
    argv: list[str] = [paths.join_path(qd, paths.qemu_binary_name(platform), platform)]

    argv += ["-L", _path(PC_BIOS_DIR, qd, platform)]
    mtype = model.MACHINE_TYPE
    if m.decr_cap_ms > 0:
        mtype += f",decr-cap-ms={int(m.decr_cap_ms)}"
    argv += ["-M", mtype, "-cpu", model.CPU_TYPE]
    argv += ["-bios", _path(m.bios or model.FIRMWARE_FILE, qd, platform)]
    argv += ["-smp", str(int(m.smp))]
    if m.vnc.strip():
        argv += ["-display", "none", "-vnc", m.vnc.strip()]
    else:
        argv += ["-display", m.display]
    argv += ["-m", str(int(m.ram_mb))]
    argv += ["-boot", "d" if model.resolved_boot_kind(m) == "cdrom" else "c"]

    if m.gpu:
        argv += ["-vga", "none"]

    audio = paths.resolve_audio(m.audio, platform)
    argv += ["-audiodev", f"{audio},id={ONBOARD_AUDIODEV}",
             "-global", f"macio-newworld.audiodev={ONBOARD_AUDIODEV}"]
    extra = split_extra_args(m.extra_args, platform)
    if _usb_audio_added(m, extra):
        argv += ["-audiodev", f"{audio},id={USB_AUDIODEV}",
                 "-device", f"usb-audio,audiodev={USB_AUDIODEV}"]
    if m.cd_audio and _has_cd(m):
        # The ATA-100 CDs are made from -drive index=, so the property goes on every ide-cd.
        if not _usb_audio_added(m, extra):
            argv += ["-audiodev", f"{audio},id={CD_AUDIODEV}"]
        argv += ["-global", f"ide-cd.audiodev={cd_audiodev_id(m, extra)}"]

    if m.gpu:
        argv += ["-device", gpu_option(m.gpu, qd, platform)]
    if m.usb_tablet:
        # per mille of each edge Mac OS X cuts off a tablet's range
        argv += ["-device", "usb-tablet,axis-inset=75"]

    if m.share.volume_on:
        argv += ninep_args(m)
    argv += ["-nic", nic_option(m.network)]
    argv += drive_tokens(m, machine_dir, platform)
    argv += prom_env_tokens(m)
    if platform == "darwin":
        argv += usbhost.qemu_tokens([(u.id, u.speed) for u in m.usb_host_devices])
    elif paths.is_windows(platform) and owned:
        argv += usbhost.qemu_tokens([(u.id, u.speed) for u in m.usb_host_devices
                                     if u.id in owned])
    if m.rtc_base.strip():
        argv += ["-rtc", f"base={m.rtc_base.strip()}"]
    argv += extra
    return argv


# QEMU writes nvram.img itself; a sudo run gets it back.
OWNED_SETTINGS_FILES = (model.NVRAM_FILE,)


def extra_count(m: Machine, platform: str = paths.HOST_PLATFORM) -> int:
    return len(split_extra_args(m.extra_args, platform))


def render_shell(argv: list[str], sudo: bool = False, extra: int = 0) -> str:
    return paths.render_shell(argv, HEADER_NOTE, OWNED_SETTINGS_FILES, sudo, extra)


def render_bat(argv: list[str], extra: int = 0, title: str = "") -> str:
    return paths.render_bat(argv, HEADER_NOTE, extra, title)


def render_launcher(argv: list[str], platform: str = paths.HOST_PLATFORM, sudo: bool = False,
                    extra: int = 0, title: str = "") -> str:
    return paths.render_launcher(argv, HEADER_NOTE, platform, sudo, OWNED_SETTINGS_FILES, extra,
                                 title)


def launcher_text(m: Machine, qemu_dir: str, machine_dir: str,
                  platform: str = paths.HOST_PLATFORM, owned=None) -> str:
    return render_launcher(build_argv(m, qemu_dir, machine_dir, platform, owned), platform,
                           needs_sudo(m, platform), extra_count(m, platform), m.name)


def write_launcher(m: Machine, qemu_dir: str, machine_dir: str,
                   platform: str = paths.HOST_PLATFORM, owned=None):
    """Writes the launcher only; the NVRAM file is QEMU's to create."""
    from pathlib import Path
    import os
    import stat
    argv = build_argv(m, qemu_dir, machine_dir, platform, owned)
    text = render_launcher(argv, platform, needs_sudo(m, platform), extra_count(m, platform),
                           m.name)
    path = Path(machine_dir) / paths.launcher_name(platform)
    path.write_text(text, encoding="utf-8", newline="")
    if not paths.is_windows(platform):
        st = os.stat(path)
        os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path, argv
