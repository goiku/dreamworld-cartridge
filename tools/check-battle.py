"""Offline regression checks. Run with the server Python and pass the runtime directory."""
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import runpy
import socket
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch


def check_friends(launch):
    def device(ip, os_name="windows", online=True):
        return dict(UserID=42, Online=online, OS=os_name, HostName="Laptop",
                    TailscaleIPs=["fd7a:115c:a1e0::1", ip])

    me = "100.64.2.1"
    first, second = "100.64.2.2", "100.64.2.3"
    peers = {"a": device(first), "b": device(second), "offline": device("100.64.2.4", online=False),
             "mobile": device("100.64.2.5", "android"), "self": device(me), "invalid": device("10.1.2.3"),
             "expired": dict(device("100.64.2.6"), Expired=True)}
    status = dict(BackendState="Running", Self=device(me), Peer=peers,
                  User={"42": {"DisplayName": "小林\n", "LoginName": "private@example.com"}})
    mine, rows = launch["online_computers"](status)
    assert mine == me and rows == [("小林", "Laptop", first, "a"), ("小林", "Laptop", second, "b")]
    empty = dict(status, Peer=None)
    assert launch["online_computers"](empty) == (me, [])

    def select(host, snapshots, inputs):
        responses = [json.dumps(snapshot) for snapshot in snapshots]
        with patch.object(subprocess, "check_output", side_effect=responses), \
                patch("builtins.input", side_effect=inputs), patch("builtins.print"):
            return launch["choose_friend"](host)

    assert select(True, [empty, status, status], ["", "2"]) == (me, second)
    # A new peer with the same address and label must not inherit a stale selection.
    replaced = dict(status, Peer={"new": device(first)})
    assert select(False, [status, replaced, status, status], ["1", "2"]) == (me, second)
    assert select(False, [status, empty, status, status], ["1", "1"]) == (me, first)
    assert select(True, [empty], ["m", me, second]) == (me, second)
    print("PASS: online PCs, multiple devices, refresh, stale selections, offline and manual mode")


def check_dns(launch, interfaces):
    vpn = launch["vpn"]
    nic = interfaces[0]
    mine = str(nic.ip)
    ds = str(nic.ip + 1)
    extra = ipaddress.IPv4Interface("100.80.0.1/32")
    with patch("builtins.input", side_effect=AssertionError("asked for DS IP")):
        bind, peers = launch["choose_console"]([nic, extra], {})
    assert bind == mine and peers.address is None
    with patch("builtins.input", return_value="2"):
        assert launch["choose_console"](interfaces, {})[0] == str(interfaces[1].ip)
    dns = vpn.GameDNS(bind, peers)
    dns.connection_made(Mock())
    gw = vpn.BattleGateway(peers, "100.64.10.1")
    gw.tunnel = Mock()
    valid = vpn.DNSRecord.question("conntest.nintendowifi.net").pack()
    for addr in [mine, "10.23.8.40", "192.168.50.0", "192.168.50.255", "100.80.0.1"]:
        dns.datagram_received(valid, (addr, 1555))
    for packet in [b"garbage", valid[:18], vpn.DNSRecord.parse(valid).reply().pack(),
                   vpn.DNSRecord.question("example.com").pack(),
                   vpn.DNSRecord.question("nas.nintendowifi.net", "AAAA").pack()]:
        dns.datagram_received(packet, (ds, 1555))
    assert peers.address is None and gw.ds is None
    dns.transport.sendto.assert_not_called()
    gw.receive_local(27900, b"before", (ds, 4567))
    gw.tunnel.sendto.assert_not_called()
    dns.datagram_received(valid, (ds, 1555))
    assert ds in peers and gw.ds == ds
    answer, dest = dns.transport.sendto.call_args.args
    assert dest == (ds, 1555) and str(vpn.DNSRecord.parse(answer).rr[0].rdata) == mine
    other = str(nic.ip + 2)
    dns.datagram_received(valid, (other, 1555))
    assert dns.transport.sendto.call_count == 1 and other not in peers
    gw.receive_local(27900, b"other", (other, 4567))
    gw.tunnel.sendto.assert_not_called()
    gw.receive_local(27900, b"first", (ds, 4567))
    gw.tunnel.sendto.assert_called_once()
    assert vpn.decode_packet(gw.tunnel.sendto.call_args.args[0]) == (4567, 27900, b"first")
    second = vpn.AutoConsole(nic)
    dns = vpn.GameDNS(mine, second)
    dns.connection_made(Mock())
    dns.datagram_received(vpn.DNSRecord.question("syachi2ds.available.gs.nintendowifi.net").pack(), (other, 1556))
    assert second.address == other and gw.ds == ds
    print("PASS: DNS detection, ignored unrelated requests, one console per session, fresh IP after restart")


async def check_first_connection(vpn):
    """Send a real DNS packet and immediately use the reply to connect to the TCP bridge on loopback."""
    loop = asyncio.get_running_loop()
    bind, client, server = "127.249.20.1", "127.249.20.2", "127.249.20.3"
    with patch.object(vpn, "LAN", (ipaddress.IPv4Network("127.249.20.0/24"),)):
        peers = vpn.AutoConsole(ipaddress.IPv4Interface(bind + "/24"))
    async def echo(reader, writer):
        writer.write(await reader.readexactly(4))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    async with await asyncio.start_server(echo, server, 0) as backend:
        port = backend.sockets[0].getsockname()[1]
        bridge = vpn.tcp_bridge(server, port, peers)
        async with await asyncio.start_server(bridge, bind, port):
            transport, _ = await loop.create_datagram_endpoint(lambda: vpn.GameDNS(bind, peers), local_addr=(bind, 0))
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setblocking(False)
                    s.bind((client, 0))
                    packet = vpn.DNSRecord.question("nas.nintendowifi.net").pack()
                    await loop.sock_sendto(s, packet, transport.get_extra_info("sockname"))
                    data, _ = await loop.sock_recvfrom(s, 512)
                    ip = str(vpn.DNSRecord.parse(data).rr[0].rdata)
                    assert ip == bind and client in peers
                reader, writer = await asyncio.open_connection(ip, port, local_addr=(client, 0))
                try:
                    writer.write(b"test")
                    await writer.drain()
                    assert await reader.readexactly(4) == b"test"
                finally:
                    writer.close()
                    await writer.wait_closed()
            finally:
                transport.close()
    print("PASS: the first DNS reply and subsequent TCP connection used the same console")


def check(runtime, tmp):
    os.environ["DW_SAVE_DIR"] = str(tmp)
    state = tmp / "test-state.json"
    os.environ["DW_RELAY_STATE"] = str(state)
    sys.path[:0] = [str(runtime / "game_sync_server"), str(runtime)]
    from entralinked.network.matchmaking import addresses, rooms, nat
    from entralinked.network.matchmaking.directory import GAME, MatchDirectory, Negotiator, Pairing, Room
    from entralinked.network.gamespy.presence import GameSpyPresence
    from entralinked.network.gamespy.match_message import rewrite_buddy_match
    from entralinked.utility.db_manager import db

    launch = runpy.run_path(str(Path(__file__).with_name("battle-connect.py")))
    check_friends(launch)
    lan = ["192.168.50.20", "10.23.8.7"]
    aliases = ["127.64.0.1", "127.64.0.2"]
    sockets = [(addr, 31000 + i) for i, addr in enumerate(aliases)]
    interfaces = [ipaddress.IPv4Interface(ip + "/24") for ip in lan]
    check_dns(launch, interfaces)
    asyncio.run(asyncio.wait_for(check_first_connection(launch["vpn"]), 6))
    peers = {addr: {"udp_ports": {str(port): 49100}, "relay_ip": lan[i]}
             for i, (addr, port) in enumerate(sockets)}
    state.write_text(json.dumps({"version": 2, "peers": peers}), encoding="utf-8")
    directory = MatchDirectory()
    pair = Pairing()
    context = NS(matcher=directory, user_manager=NS(gts_peer_profile=lambda addr: aliases.index(addr) + 1),
                 presence=NS(are_buddies=lambda a, b: True))
    for i, ep in enumerate(sockets):
        directory.rooms[ep] = Room(ep, b"test", b"", {"gamename": GAME}, i+1, True)
        pair.peers[i] = Negotiator(i+1, ep, ep)
        directory.nat_sockets[ep] = Mock()
        directory.qr_sockets[ep] = Mock()
    directory.pairings[b"test"] = pair
    nat._offer(directory, b"test", pair, 2)
    for i, src in enumerate(sockets):
        dst = sockets[1-i]
        a, b = socket.inet_aton(lan[i]), socket.inet_aton(lan[1-i])
        with patch.object(socket, "socket") as sock:
            sock.return_value.__enter__.return_value.getsockname.return_value = (lan[i], 0)
            assert launch["lan_for_ds"](str(interfaces[i].ip + 1), interfaces) == lan[i]
            try:
                launch["lan_for_ds"](str(interfaces[1-i].ip + 1), interfaces)
            except ValueError:
                pass
            else:
                raise AssertionError("Off-link console address accepted")
        assert addresses.visible_endpoint(src) == (lan[i], src[1])
        assert addresses.visible_endpoint(src, viewer=dst[0]) == (lan[1-i], src[1])
        assert addresses.visible_endpoint(src, viewer="127.64.0.99") is None
        assert addresses.visible_endpoint((src[0], 31900), viewer=dst[0]) is None
        assert directory.nat_sockets[src].sendto.call_args.args[0][12:18] == a + struct.pack(">H", dst[1])
        msg = GameSpyPresence._status(NS(client_address=src, status_number=1, status_text="", location=""),
                                      NS(client_address=dst))
        assert f"|ip|{int.from_bytes(b, 'big')}|" in msg
        prefix = b"\0" * 9 + (GAME.encode() + b"\0") * 2
        with patch.object(rooms.EncTypeX, "encrypt", side_effect=lambda key, challenge, body: body):
            listing = rooms.discovery(context, prefix + b"12345678" + b"\0"*6, src)
        assert (a + struct.pack(">H", dst[1])) * 2 in listing and b not in listing
        expected = b + struct.pack("<I", src[1])
        raw = a + struct.pack("<I", 49100)
        for data in (raw, a + struct.pack("<I", src[1]), expected):
            assert addresses.rewrite_match_data(src[0], 90, 6, data, viewer=dst[0]) == expected
            text = "GPCM11vMAT\x06" + data[:4].hex() + "/" + data[4:].hex()
            assert rewrite_buddy_match(src[0], text, viewer=dst[0]).endswith(b.hex()+"/"+expected[4:].hex())
        msg = b"SBCM" + struct.pack("<IBBH4sI", 90, 6, 8, 49100, a, i+1) + raw
        rooms.forward_reservation(context, b"\0\0\2" + a + struct.pack(">H", dst[1]) + msg, src)
        forwarded = directory.qr_sockets[dst].sendto.call_args.args[0]
        assert forwarded.endswith(expected) and forwarded[21:27] == struct.pack("<H", src[1]) + b
    state.write_text(json.dumps({"version": 1, "relay_ip": lan[0], "peers": peers}), encoding="utf-8")
    assert addresses.visible_endpoint(sockets[1]) == (lan[0], sockets[1][1])
    local = ("192.168.1.54", 3000)
    assert addresses.visible_endpoint(local) == local
    db.close()
    print("PASS: route selection, room list, presence, friend invitations, reservations, NAT, legacy and local LAN")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        check(Path(sys.argv[1] if len(sys.argv) > 1 else "runtime").resolve(), Path(scratch))
