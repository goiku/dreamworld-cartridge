# /// script
# requires-python = ">=3.11"
# dependencies = ["dnslib==0.9.26"]
# ///
"""Interactive Windows front end for the Dream World two-console relay."""
import asyncio
import importlib.util
import ipaddress
import json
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


def tailscale(*args):
    exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    return subprocess.check_output([str(exe) if exe.is_file() else "tailscale.exe", *args],
                                   timeout=6, stderr=subprocess.DEVNULL, encoding="utf-8").strip()


def local_tail():
    try:
        result = tailscale("ip", "-4")
        if vpn.IPv4Address(result) in vpn.TAILNET:
            return result
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return ask("本机的 Tailscale IPv4 地址：", lambda ip: ip in vpn.TAILNET)


def tail_ip(device):
    if not isinstance(device, dict) or not isinstance(device.get("TailscaleIPs"), list):
        return None
    for value in device["TailscaleIPs"]:
        try:
            if isinstance(value, str) and vpn.IPv4Address(value) in vpn.TAILNET:
                return value
        except ValueError:
            continue
    return None


def display(value):
    # Device names come from other users. Never print control codes or full email addresses.
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value.partition("@")[0] if c.isprintable()).strip()[:48]


def online_computers(status):
    me = status.get("Self") or {}
    mine = tail_ip(me)
    if status.get("BackendState") != "Running" or not mine:
        raise ValueError("请先启动 Tailscale 并登录。")
    users = status.get("User") or {}
    peers = status.get("Peer") or {}
    if not isinstance(users, dict) or not isinstance(peers, dict):
        raise ValueError("无法读取设备列表。")
    devices = []
    for key, peer in peers.items():
        ip = tail_ip(peer)
        if not ip or ip == mine or peer.get("Online") is not True or peer.get("Expired"):
            continue
        if str(peer.get("OS", "")).lower() in ("ios", "android", "tvos", "ipados"):
            continue
        user = users.get(str(peer.get("UserID"))) or {}
        owner = display(user.get("DisplayName")) or display(user.get("LoginName")) or "未知用户"
        name = display(peer.get("HostName")) or display(peer.get("DNSName")).partition(".")[0] or "未命名设备"
        devices.append((owner, name, ip, key))
    return mine, sorted(devices)


def read_computers():
    try:
        status = json.loads(tailscale("status", "--json"))
        if not isinstance(status, dict):
            raise TypeError
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        raise ValueError("无法读取 Tailscale 在线列表，请检查是否已安装并登录。") from exc
    return online_computers(status)


def choose_friend(host):
    role = "来访好友" if host else "房主"
    while True:
        mine, devices = None, []
        try:
            mine, devices = read_computers()
        except ValueError as exc:
            print(exc)
        if devices:
            print(f"\n在线好友 · 请选择{role}的电脑（Tailscale 在线，游戏连接稍后确认）")
            for index, (owner, name, ip, _) in enumerate(devices, 1):
                print(f"  {index}. {owner}  ·  {name}  ({ip})")
        elif mine:
            print("暂无在线好友电脑。请让对方登录同一个 Tailscale 私网，然后按回车刷新。")
        choice = input("输入编号选电脑，回车刷新，M 手动输入，Q 退出：").strip().lower()
        if choice == "q":
            raise SystemExit(0)
        if choice == "m":
            mine = mine or local_tail()
            print("本机 Tailscale 地址：", mine)
            return mine, ask("对方电脑的 Tailscale IPv4 地址：", lambda ip: ip in vpn.TAILNET and str(ip) != mine)
        if choice in ("", "r"):
            continue
        if choice not in {str(i) for i in range(1, len(devices) + 1)}:
            print("请从当前列表中选择编号。")
            continue
        selected = devices[int(choice) - 1]
        # Recheck the selected node, not the row number, before granting it access.
        try:
            current, updated = read_computers()
        except ValueError as exc:
            print(exc)
            continue
        if current != mine or selected not in updated:
            print("所选设备已离线或信息已变更，请重新选择。")
            continue
        print(f"已选择{role}：{selected[0]} · {selected[1]}")
        return mine, selected[2]


def verify_local(ip):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.bind((ip, 0))
        except OSError as ex:
            raise ValueError(f"本机没有可用地址 {ip}。请检查网络连接和地址。") from ex


def local_networks(labels=None):
    """Return preferred on-link IPv4 interfaces, including Windows mobile hotspots."""
    command = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
               "Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred -ErrorAction Stop | "
               "Where-Object { !$_.SkipAsSource } | "
               "ForEach-Object { Write-Output ($_.IPAddress + '/' + $_.PrefixLength + ' ' + $_.InterfaceAlias) }")
    try:
        result = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                         timeout=12, stderr=subprocess.DEVNULL, encoding="utf-8")
        interfaces = []
        for line in result.splitlines():
            if line.strip():
                cidr, _, name = line.strip().partition(" ")
                nic = ipaddress.IPv4Interface(cidr)
                interfaces.append(nic)
                if labels is not None:
                    labels[nic] = name
        return interfaces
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


def choose_console(interfaces, labels, manual=False):
    choices = [nic for nic in interfaces if nic.network.prefixlen <= 30
               and any(nic.network.subnet_of(block) for block in vpn.LAN)]
    if not manual and choices:
        if len(choices) == 1:
            nic = choices[0]
        else:
            print("发现多个网络，请选掌机连接的 Wi-Fi、热点或有线网络。")
            for i, item in enumerate(choices, 1):
                print(f"  {i}. {labels.get(item, '')}  {item.ip}")
            while True:
                number = input("网络编号：").strip()
                if number in [str(i) for i in range(1, len(choices) + 1)]:
                    nic = choices[int(number) - 1]
                    break
        return str(nic.ip), vpn.AutoConsole(nic, (item.ip for item in interfaces))
    if not manual:
        print("未检测到可用的局域网网卡。请先连接与掌机互通的网络，再重新启动。")
        raise ValueError("若已知掌机 IP，可在启动命令后加 --manual 手动指定。")
    ds = ask("本地掌机的 IPv4 地址：", vpn.is_lan)
    return lan_for_ds(ds, interfaces), frozenset([ds])


async def run(host, mine, other, lan, peers):
    jobs = []
    if host:
        jobs.append(vpn.serve(mine, frozenset([mine, other]), "127.0.0.1", "127.0.0.1", False,
                              relay_ip=lan, state_file=HERE / "battle-state.json", no_web=True))
    hub = mine if host else other
    jobs.append(vpn.serve(lan, peers, hub, hub, True, tail_ip=mine, relay_ip=lan, no_web=True))
    await asyncio.gather(*jobs)


def main(host):
    print("房主 · 请先开 Battle-Server.cmd" if host else "加入 · 请让房主先开服并启动转接")
    mine, other = choose_friend(host)
    verify_local(mine)
    labels = {}
    lan, peers = choose_console(local_networks(labels), labels, "--manual" in sys.argv[2:])
    verify_local(lan)
    print(f"自动识别到本机地址。本地掌机的首选 DNS 请填 {lan}。")
    print("等待两边都出现 Battle hub confirmed the connection。若未连通，请确认双方都使用新版转接。")
    if isinstance(peers, vpn.AutoConsole):
        print("连通后请在掌机上做连接测试或进入 Wi-Fi 俱乐部。等待本地掌机联网，自动识别第一台。")
        print("请在可信网络上使用。换掌机或 IP 改变后，退出联机并重开此窗口。")
    print("保持窗口打开。游戏退出联网后，按 Ctrl+C 停止。")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(run(host, mine, other, lan, peers))


if __name__ == "__main__":
    try:
        main(sys.argv[1] == "host")
    except (EOFError, KeyboardInterrupt):
        pass
    except (OSError, ValueError) as exc:
        print("启动失败：", exc)
        print("若提示端口被占用，请确认已关闭局域网模式，且没有重复开启转接。")
        sys.exit(1)
