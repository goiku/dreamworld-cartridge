"""Offline regression checks. Run with the server Python and pass the runtime directory."""
import ipaddress
import json
import os
from pathlib import Path
import runpy
import socket
import struct
import sys
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch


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
    lan = ["192.168.50.20", "10.23.8.7"]
    aliases = ["127.64.0.1", "127.64.0.2"]
    sockets = [(addr, 31000 + i) for i, addr in enumerate(aliases)]
    interfaces = [ipaddress.IPv4Interface(ip + "/24") for ip in lan]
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
