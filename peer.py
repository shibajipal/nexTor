# peer.py
# this file consists of helper functions that help to find out the peer 


import random
import struct
from urllib.parse import urlparse
import bencodepy
import requests
import socket
import threading
import ipaddress
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_UDP_TRACKER_TIMEOUT = 2.0
_UDP_TRACKER_RETRIES = 1


def _is_ipv4_mapped_or_nat64(addr_str):
    try:
        ip_obj = ipaddress.ip_address(addr_str)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return True
    if ip_obj.ipv4_mapped is not None:
        return True
    return any(ip_obj in net for net in _NAT64_NETS)


def _udp_exchange(sock, packet, expected_action, expected_tid, min_len, bufsize=4096, retries=2):
    for attempt in range(retries + 1):
        sock.send(packet)
        ignored_packets = 0
        while True:
            try:
                resp = sock.recv(bufsize)
            except socket.timeout:
                if attempt < retries:
                    break  # retransmit
                raise
            if len(resp) < 8:
                ignored_packets += 1
                if ignored_packets >= 10:
                    break
                continue
            action, resp_tid = struct.unpack(">II", resp[:8])
            if resp_tid != expected_tid:
                ignored_packets += 1
                if ignored_packets >= 10:
                    break
                continue  # stale/unrelated packet
            if action == 3:
                err_msg = resp[8:].decode("utf-8", errors="replace")
                raise RuntimeError(f"UDP tracker error: {err_msg}")
            if action != expected_action or len(resp) < min_len:
                ignored_packets += 1
                if ignored_packets >= 10:
                    break
                continue
            return resp
    raise TimeoutError("UDP tracker timed out")


def _parse_udp_peers(family, sockaddr, peer_data, leechers, seeders):
    if not peer_data:
        return []

    if family == socket.AF_INET or _is_ipv4_mapped_or_nat64(sockaddr[0]):
        stride, ip_len = 6, 4
    elif len(peer_data) % 18 != 0 and len(peer_data) % 6 == 0:
        stride, ip_len = 6, 4
    elif len(peer_data) % 18 == 0:
        total_reported = leechers + seeders
        if total_reported > 0 and (len(peer_data) // 6) > total_reported >= (len(peer_data) // 18):
            stride, ip_len = 18, 16
        else:
            chunk_count = len(peer_data) // 18
            valid_v6 = 0
            for i in range(0, len(peer_data), 18):
                raw_ip = peer_data[i : i + 16]
                ip_obj = ipaddress.IPv6Address(raw_ip)
                if (raw_ip[0] & 0xE0) == 0x20 or ip_obj.ipv4_mapped is not None:
                    valid_v6 += 1
            if valid_v6 * 10 >= chunk_count * 7:
                stride, ip_len = 18, 16
            else:
                stride, ip_len = 6, 4
    else:
        stride, ip_len = 6, 4

    usable_len = len(peer_data) - (len(peer_data) % stride)
    all_peers = []
    for i in range(0, usable_len, stride):
        ip_obj = ipaddress.ip_address(peer_data[i : i + ip_len])
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        peer_port = struct.unpack(">H", peer_data[i + ip_len : i + stride])[0]
        if peer_port == 0:
            continue
        if isinstance(ip_obj, ipaddress.IPv6Address):
            all_peers.append(f"[{ip_obj}]:{peer_port}")
        else:
            all_peers.append(f"{ip_obj}:{peer_port}")
    return all_peers


def _query_udp_endpoint(candidate, info_hash, peer_id_bytes, port, uploaded, downloaded, left, event):
    family, socktype, proto, sockaddr = candidate
    sock = socket.socket(family, socktype, proto)
    try:
        sock.settimeout(_UDP_TRACKER_TIMEOUT)
        sock.connect(sockaddr)  # pins remote IP/port and filters incoming packets

        tid = random.randint(0, 2**32 - 1)
        connect_req = struct.pack(">QII", 0x41727101980, 0, tid)
        connect_resp = _udp_exchange(
            sock, connect_req, expected_action=0, expected_tid=tid, min_len=16,
            retries=_UDP_TRACKER_RETRIES,
        )
        _, _, connection_id = struct.unpack(">IIQ", connect_resp[:16])

        tid = random.randint(0, 2**32 - 1)
        key = random.randint(0, 2**32 - 1)
        announce_req = (
            struct.pack(">QII", connection_id, 1, tid)
            + info_hash
            + peer_id_bytes
            + struct.pack(">QQQ", downloaded, left, uploaded)
            + struct.pack(">IIIiH", event, 0, key, -1, port)
        )
        announce_resp = _udp_exchange(
            sock, announce_req, expected_action=1, expected_tid=tid, min_len=20,
            bufsize=65535, retries=_UDP_TRACKER_RETRIES,
        )

        _, _, _, leechers, seeders = struct.unpack(">IIIII", announce_resp[:20])
        peers = _parse_udp_peers(family, sockaddr, announce_resp[20:], leechers, seeders)
        return peers, None
    except Exception as exc:
        return [], exc
    finally:
        sock.close()


def _query_udp_family(candidates, info_hash, peer_id_bytes, port, uploaded, downloaded, left, event):
    if not candidates:
        return [], None

    executor = ThreadPoolExecutor(max_workers=min(4, len(candidates)), thread_name_prefix="udp-address")
    futures = {
        executor.submit(
            _query_udp_endpoint, candidate, info_hash, peer_id_bytes, port, uploaded, downloaded, left, event
        )
        for candidate in candidates
    }
    last_err = None
    any_success = False
    try:
        while futures:
            completed, futures = wait(futures, return_when=FIRST_COMPLETED)
            for future in completed:
                peers, err = future.result()
                if err is None:
                    any_success = True
                    if peers:
                        return peers, None
                    continue
                last_err = err
        return [], None if any_success else last_err
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def parse_peer_address(peer_address):
    if peer_address.startswith("["):
        host, port_str = peer_address[1:].split("]:", 1)
        return host, int(port_str)
    host, port_str = peer_address.rsplit(":", 1)
    return host, int(port_str)

# def find_udp_peers(tracker, info_hash, peer_id = "a"*20, port=6881, uploaded=0, downloaded=0, left=2**31-1):
#     parsed = urlparse(tracker)
#     HOST = parsed.hostname
    
#     PORT = parsed.port or 6969
    
#     if not HOST:
#         raise ValueError(f"Invalid UDP tracker URL: {tracker}")
    
#     sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
#     sock.settimeout(5)
    
#     transaction_id = random.randint(0, 2**32-1)
#     connect_request = struct.pack(">QII", 0x41727101980, 0, transaction_id)
#     sock.sendto(connect_request, (HOST, PORT))
#     response = sock.recv(16)
#     action, response_transaction_id, connection_id = struct.unpack(">IIQ", response)
    
    
#     transaction_id = random.randint(0, 2**32 - 1)
#     announce_request = struct.pack(">QII", connection_id, 1, transaction_id)
    
#     announce_request += info_hash
#     announce_request += peer_id.encode()
#     announce_request += struct.pack(">QQQ", downloaded, left, uploaded)
#     announce_request += struct.pack(">IIIiH", 0, 0, random.randint(0, 2**32 - 1), -1, port)
#     sock.sendto(announce_request, (HOST, PORT))
#     response = sock.recv(4096)
#     sock.close()
    
#     action, resp_tid, interval, leechers, seeders = struct.unpack(">IIIII", response[:20])
#     # print(f"tracker: {tracker}, leechers: {leechers}, seeders: {seeders}")
    
#     peer_data = response[20:]
#     all_peers = []
#     for i in range(0, len(peer_data), 6):
#         ip = ".".join(str(b) for b in peer_data[i:i+4])
        
#         port = struct.unpack(">H", peer_data[i+4:i+6])[0]
#         all_peers.append(f"{ip}:{port}")
#     # print(all_peers)
#     return all_peers

def find_udp_peers(tracker, info_hash, peer_id="-NT0001-123456789012", port=6881,
                   uploaded=0, downloaded=0, left=2**31 - 1, event=0):
    tracker_str = (tracker.decode() if isinstance(tracker, bytes) else tracker).strip()
    parsed = urlparse(tracker_str)
    HOST = parsed.hostname
    PORT = parsed.port or 6969
    if not HOST:
        raise ValueError(f"Invalid UDP tracker URL: {tracker_str}")

    peer_id_bytes = peer_id if isinstance(peer_id, bytes) else peer_id.encode()
    if len(info_hash) != 20 or len(peer_id_bytes) != 20:
        raise ValueError("info_hash and peer_id must be 20 bytes")

    addr_infos = socket.getaddrinfo(HOST, PORT, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    seen_addrs = set()
    ipv4_addrs = []
    ipv6_addrs = []
    for family, socktype, proto, _, sockaddr in addr_infos:
        key = (family, sockaddr[:2])
        if key in seen_addrs:
            continue
        seen_addrs.add(key)
        if family == socket.AF_INET:
            ipv4_addrs.append((family, socktype, proto, sockaddr))
        elif family == socket.AF_INET6:
            ipv6_addrs.append((family, socktype, proto, sockaddr))

    family_groups = [group for group in (ipv4_addrs, ipv6_addrs) if group]
    if not family_groups:
        return []

    args = (info_hash, peer_id_bytes, port, uploaded, downloaded, left, event)
    if len(family_groups) == 1:
        results = [_query_udp_family(family_groups[0], *args)]
    else:
        with ThreadPoolExecutor(max_workers=len(family_groups)) as executor:
            futures = [executor.submit(_query_udp_family, group, *args) for group in family_groups]
            results = [future.result() for future in futures]

    all_peers = []
    seen_peers = set()
    any_success = False
    last_err = None
    for peers, err in results:
        if err is None:
            any_success = True
            for peer in peers:
                if peer not in seen_peers:
                    seen_peers.add(peer)
                    all_peers.append(peer)
        else:
            last_err = err

    if not any_success and last_err is not None:
        raise last_err
    return all_peers

def read_exactly(sock, n):
    data = b""
    while len(data) < n:
        packet = sock.recv(n - len(data))
        if not packet:
            raise ConnectionError("Peer closed connection")
        data += packet
    return data


def tcp_handshake(sock,
                  info_hash,
                  peer_id="a"*20,
                  type="torrent"):
    if type == "magnet":
        reserved_bytes = b"\x00" * 5 + b"\x10" + b"\x00" * 2
    else:
        reserved_bytes = b"\x00" * 8
    message = (19).to_bytes(1, "big") + "BitTorrent protocol".encode() + reserved_bytes + info_hash + peer_id.encode()
    # print(message)
    sock.send(message)
    data = read_exactly(sock, 68)
    received_peer_id = data[48:68].hex()
    return received_peer_id



def extension_handshake(peer):
    # send extension handshake (msg_id=20, ext_id=0)
    ext_handshake_payload = bencodepy.encode({b"m": {b"ut_metadata": 1}})
    ext_message = (len(ext_handshake_payload) + 2).to_bytes(4, "big") + (20).to_bytes(1, "big") + (0).to_bytes(1, "big") + ext_handshake_payload
    peer.send(ext_message)
    
    # wait for peer's extension handshake response
    while True:
        length_prefix = read_exactly(peer, 4)
        message_length = int.from_bytes(length_prefix, "big")
        message_body = read_exactly(peer, message_length)
        if message_body[0] == 20 and message_body[1] == 0:
            peer_ext_handshake = bencodepy.decode(message_body[2:])
            peer_metadata_id = peer_ext_handshake[b"m"][b"ut_metadata"]
            metadata_size = peer_ext_handshake.get(b"metadata_size", 0)
            break
    return peer_metadata_id, metadata_size

def find_peers(tracker,
               info_hash,
               peer_id="a"*20,
               port=6881,
               uploaded=0,
               downloaded=0,
               left=2 ** 31 - 1,
               compact=1):
    
    payload = {"info_hash": info_hash,
               "peer_id": peer_id,
               "port": port,
               "uploaded": uploaded,
               "downloaded": downloaded,
               "left": left,
               "compact": compact}
    
    r = requests.get(tracker, params=payload, timeout=5)
    
    data = bencodepy.decode(r.content)
    # print("data", data)
    # print(data)
    p = data[b"peers"]
    all_peers = []
    if isinstance(p, bytes):
        p = [i for i in p]
        for i in range(0, len(p), 6):
                ip = [str(p[x]) for x in range(i, i + 4)]
                ip = ".".join(ip)
                port_bytes = [p[i + 4], p[i + 5]]
                port_hex = "".join([f"{b:02x}" for b in port_bytes])
                port = int(port_hex, 16)
                final_peer = ip + ":" + str(port)
                all_peers.append(final_peer)
    elif isinstance(p, list):
        for i in p:
            all_peers.append(i[b'ip'].decode() + ":" + str(i[b'port']))
    # print(all_peers)
    
    return all_peers

def find_peers_auto(tracker, info_hash, **kwargs):
    tracker_str = (tracker.decode() if isinstance(tracker, bytes) else tracker).strip()
    if tracker_str.lower().startswith("udp://"):
        return find_udp_peers(tracker_str, info_hash, **kwargs)
    else:
        kwargs.pop("event", None)
        return find_peers(tracker, info_hash, **kwargs)














class PeerSession:

    def __init__(self, host, port, info_hash, peer_id = "a"*20, is_magnet=False):

        self.host = host
        self.port = port
        self.info_hash = info_hash
        self.peer_id = peer_id
        self.is_magnet = is_magnet
        self.sock = None
        self.remote_peer_id = None                 
        self.bitfield = None
        self.have_pieces = set()
        self.has_all = False
        self.is_choking = True
        self.is_interested = False
        self.peer_choking = True
        self.peer_interested = False
        self.send_lock = threading.Lock()
        
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=10)
        
        handshake_type = "magnet" if self.is_magnet else "torrent"
        self.remote_peer_id = tcp_handshake(sock=self.sock,
                                            info_hash=self.info_hash,
                                            peer_id=self.peer_id,
                                            type=handshake_type)
        self.bitfield_wait()
        self.interested_send()
        self.unchoke_send()
        self.unchoke_wait()
        
        # use a responsive timeout for data transfer (45s)
        self.sock.settimeout(45)
        
        
        
    def read_message(self):
        length_prefix = read_exactly(self.sock, 4)
        message_length = int.from_bytes(length_prefix, "big")
        if message_length == 0:
            return None, None
        message_body = read_exactly(self.sock, message_length)
        return message_body[0], message_body[1:]

    def has_piece(self, piece_index):
        if self.has_all or piece_index in self.have_pieces:
            return True
        if self.bitfield is None:
            return True
        
        byte_index = piece_index // 8
        bit_index = 7 - (piece_index % 8)
        
        if byte_index >= len(self.bitfield):
            return False
        return bool(self.bitfield[byte_index] & (1 << bit_index))


    def disconnect(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        
    def bitfield_wait(self):
        # We wait for a short time for bitfield. If we get other messages like HAVE (4), UNCHOKE (1),
        # or EXTENSION (20), we process them but we might exit the bitfield loop if it's clear 
        # the bitfield phase is over.
        self.sock.settimeout(3.0)
        try:
            while True:
                msg_id, payload = self.read_message()
                if msg_id == 5:
                    self.bitfield = payload
                    break
                elif msg_id == 20:
                    if payload and payload[0] == 0:
                        peer_ext_handshake = bencodepy.decode(payload[1:])
                        if b"m" in peer_ext_handshake and b"ut_metadata" in peer_ext_handshake[b"m"]:
                            self.peer_metadata_id = peer_ext_handshake[b"m"][b"ut_metadata"]
                elif msg_id == 4 and payload and len(payload) >= 4:
                    self.have_pieces.add(int.from_bytes(payload[:4], "big"))
                elif msg_id == 14:
                    self.has_all = True
                elif msg_id == 1:
                    self.peer_choking = False
                    break
        except socket.timeout:
            pass
        finally:
            self.sock.settimeout(10.0) # restore default timeout
            
    def send(self, data):
        if self.sock:
            with self.send_lock:
                self.sock.sendall(data)

    def interested_send(self):
        msg = (1).to_bytes(4, "big") + (2).to_bytes(1, "big")
        self.send(msg)
        self.is_interested = True
        
    def unchoke_send(self):
        msg = (1).to_bytes(4, "big") + (1).to_bytes(1, "big")
        self.send(msg)
        self.is_choking = False

    def send_have(self, piece_index):
        msg = (5).to_bytes(4, "big") + (4).to_bytes(1, "big") + piece_index.to_bytes(4, "big")
        try:
            self.send(msg)
        except Exception:
            pass

    def serve_request(self, storage, payload):
        if len(payload) < 12 or not storage:
            return 0
        piece_index = int.from_bytes(payload[0:4], "big")
        begin = int.from_bytes(payload[4:8], "big")
        length = int.from_bytes(payload[8:12], "big")
        
        if length > 131072:
            return 0
            
        if not storage.has_piece(piece_index):
            return 0
            
        try:
            block_data = storage.read_block(piece_index, begin, length)
            if len(block_data) != length:
                return 0
            msg = (len(block_data) + 9).to_bytes(4, "big") + (7).to_bytes(1, "big") + piece_index.to_bytes(4, "big") + begin.to_bytes(4, "big") + block_data
            self.send(msg)
            return len(block_data)
        except Exception:
            return 0
        
    def unchoke_wait(self):
        # We don't block forever, just wait a bit for unchoke
        self.sock.settimeout(3.0)
        try:
            while True:
                msg_id, payload = self.read_message()
                if msg_id == 1:
                    self.peer_choking = False
                    break
                elif msg_id == 4 and payload and len(payload) >= 4:
                    self.have_pieces.add(int.from_bytes(payload[:4], "big"))
                elif msg_id == 14:
                    self.has_all = True
                elif msg_id == 20:
                    if payload and payload[0] == 0:
                        peer_ext_handshake = bencodepy.decode(payload[1:])
                        if b"m" in peer_ext_handshake and b"ut_metadata" in peer_ext_handshake[b"m"]:
                            self.peer_metadata_id = peer_ext_handshake[b"m"][b"ut_metadata"]
        except socket.timeout:
            pass
        finally:
            self.sock.settimeout(45.0)
                