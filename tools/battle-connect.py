# /// script
# requires-python = ">=3.11"
# dependencies = ["dnslib==0.9.26"]
# ///
"""Interactive Windows front end for the Dream World two-console relay."""
import asyncio
import importlib.util
import ipaddress
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("vpn", HERE / "DreamWorld-VPN.py")
vpn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vpn)


def ask(label, valid):
    while True:
        try:
            value = vpn.IPv4Address(input(label).strip())
            if valid(value):
                return str(value)
        except ValueError:
            pass
        print("地址不符合要求，请确认后再填。")


def local_tail():
    exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    try:
        result = subprocess.check_output([str(exe) if exe.is_file() else "tailscale.exe", "ip", "-4"],
                                         timeout=6, text=True).strip()
        if vpn.IPv4Address(result) in vpn.TAILNET:
            return result
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return ask("本机的 Tailscale IPv4 地址：", lambda ip: ip in vpn.TAILNET)


def verify_local(ip):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.bind((ip, 0))
        except OSError as ex:
            raise ValueError(f"本机没有可用地址 {ip}。请检查网络连接和地址。") from ex


def local_networks():
    """Return preferred on-link IPv4 interfaces, including Windows mobile hotspots."""
    command = ("Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred -ErrorAction Stop | "
               "Where-Object { !$_.SkipAsSource } | "
               "ForEach-Object { Write-Output ($_.IPAddress + '/' + $_.PrefixLength) }")
    try:
        result = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                         timeout=12, stderr=subprocess.DEVNULL, text=True)
        return [ipaddress.IPv4Interface(line.strip()) for line in result.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def lan_for_ds(ds, interfaces):
    # A UDP connect performs local route selection only. No packets are sent.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((ds, 53))
        address = ipaddress.IPv4Address(probe.getsockname()[0])
    target = ipaddress.IPv4Address(ds)
    if not vpn.is_lan(address) or target == address or any(target == nic.ip for nic in interfaces):
        raise ValueError("请填写本地掌机的地址，不能填写电脑地址或 Tailscale 地址。")
    if interfaces and not any(nic.ip == address and target in nic.network and
                              target not in (nic.network.broadcast_address, nic.network.network_address)
                              for nic in interfaces):
        raise ValueError("没有到掌机的直连局域网。请检查掌机 IP、Wi-Fi 和热点连接。")
    return str(address)


async def run(host, mine, other, lan, ds):
    jobs = []
    if host:
        jobs.append(vpn.serve(mine, frozenset([mine, other]), "127.0.0.1", "127.0.0.1", False,
                              relay_ip=lan, state_file=HERE / "battle-state.json", no_web=True))
    hub = mine if host else other
    jobs.append(vpn.serve(lan, frozenset([ds]), hub, hub, True, tail_ip=mine, relay_ip=lan, no_web=True))
    await asyncio.gather(*jobs)


def main(host):
    print("房主 · 请先开 Battle-Server.cmd" if host else "加入 · 请让房主先开服并启动转接")
    mine = local_tail()
    verify_local(mine)
    print("本机 Tailscale 地址（告诉对方）：", mine)
    other = ask("对方电脑的 Tailscale IPv4 地址：", lambda ip: ip in vpn.TAILNET and str(ip) != mine)
    ds = ask("本地掌机的 IPv4 地址（在路由器或热点设备列表查看）：", vpn.is_lan)
    lan = lan_for_ds(ds, local_networks())
    verify_local(lan)
    print(f"自动识别到本机地址。本地掌机的首选 DNS 请填 {lan}。")
    print("等待两边都出现 Battle hub confirmed the connection。若未连通，请确认双方都使用新版转接。")
    print("保持窗口打开。游戏退出联网后，按 Ctrl+C 停止。")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(run(host, mine, other, lan, ds))


if __name__ == "__main__":
    try:
        main(sys.argv[1] == "host")
    except (EOFError, KeyboardInterrupt):
        pass
    except (OSError, ValueError) as exc:
        print("启动失败：", exc)
        print("若提示端口被占用，请确认已关闭局域网模式，且没有重复开启转接。")
        sys.exit(1)
