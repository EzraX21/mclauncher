"""DNS SRV 查询，只为了让联机页能连上「靠 SRV 暴露端口」的服务器。

Minecraft 客户端在用户没写端口时会查 `_minecraft._tcp.<地址>`，把结果里的目标
主机和端口当作真正的服务器。不做这一步的话，这类服务器在列表里永远显示离线。

只用标准库：SRV 记录本身很小，为了它引一个 DNS 依赖不划算。查询失败一律返回
None——DNS 出了问题不该让整页服务器列表报错。
"""

from __future__ import annotations

import ipaddress
import os
import socket
import struct
import threading
import time
from typing import Optional

SRV_TYPE = 33
DNS_CLASS_IN = 1
DEFAULT_TIMEOUT = 1.5
MAX_CACHE_SECONDS = 3600

# host -> (expires_at, result)；result 是 (target, port) 或 None（没记录/查不到）
_cache: dict[str, tuple[float, Optional[tuple[str, int]]]] = {}
_cache_lock = threading.Lock()


class SrvError(ValueError):
    """DNS 响应格式不对。只在解析内部抛，对外统一变成 None。"""


def service_name(host: str) -> str:
    """拼出要查的名字，顺手把用户输入规整成 DNS 名（小写、无末尾点）。"""
    return f"_minecraft._tcp.{(host or '').strip().rstrip('.').lower()}"


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------- 报文编解码


def _encode_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna")
        if not 0 < len(raw) < 64:
            raise SrvError(f"域名里的标签长度不对：{label!r}")
        out.append(len(raw))
        out += raw
    out.append(0)
    return bytes(out)


def build_query(host: str, ident: int) -> bytes:
    name = _encode_name(service_name(host))
    header = struct.pack(">HHHHHH", ident, 0x0100, 1, 0, 0, 0)
    return header + name + struct.pack(">HH", SRV_TYPE, DNS_CLASS_IN)


def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    """读一个域名，支持压缩指针。返回 (名字, 指针之后的下一个位置)。"""
    labels: list[str] = []
    end = offset
    jumped = False
    hops = 0
    while True:
        if offset >= len(data):
            raise SrvError("域名越界")
        length = data[offset]
        if length == 0:
            if not jumped:
                end = offset + 1
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise SrvError("压缩指针越界")
            if not jumped:
                end = offset + 2
            jumped = True
            hops += 1
            if hops > 16:  # 正常报文不会这样，防死循环
                raise SrvError("压缩指针成环")
            offset = ((length & 0x3F) << 8) | data[offset + 1]
            continue
        if length & 0xC0:
            raise SrvError("不认识的标签类型")
        start = offset + 1
        stop = start + length
        if stop > len(data):
            raise SrvError("标签越界")
        labels.append(data[start:stop].decode("ascii", "replace"))
        offset = stop
        if not jumped:
            end = offset
    return ".".join(labels), end


def parse_response(data: bytes, ident: int) -> list[tuple[int, int, str, int]]:
    """解析响应里所有 SRV 记录，返回 [(priority, weight, target, port)]。

    非 SRV 记录（CNAME 之类）跳过；没有记录就是空列表，不算错误。
    """
    if len(data) < 12:
        raise SrvError("响应太短")
    resp_id, flags, qdcount, ancount, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    if resp_id != ident:
        raise SrvError("响应 ID 对不上")
    if not flags & 0x8000:
        raise SrvError("这不是响应")
    rcode = flags & 0x000F
    if rcode:
        raise SrvError(f"DNS 返回错误码 {rcode}")

    offset = 12
    for _ in range(qdcount):
        _, offset = _read_name(data, offset)
        offset += 4
        if offset > len(data):
            raise SrvError("问题段越界")

    records: list[tuple[int, int, str, int]] = []
    for _ in range(ancount):
        _, offset = _read_name(data, offset)
        if offset + 10 > len(data):
            raise SrvError("记录头越界")
        rtype, _rclass, _ttl, rdlength = struct.unpack(">HHIH", data[offset : offset + 10])
        offset += 10
        rdata = offset
        offset += rdlength
        if offset > len(data):
            raise SrvError("记录内容越界")
        if rtype != SRV_TYPE or rdlength < 7:
            continue
        priority, weight, port = struct.unpack(">HHH", data[rdata : rdata + 6])
        target, _ = _read_name(data, rdata + 6)
        records.append((priority, weight, target, port))
    return records


def pick(records: list[tuple[int, int, str, int]]) -> Optional[tuple[str, int]]:
    """按 RFC 2782 先看 priority 再看 weight；同分时取名字靠前的，保证结果稳定。"""
    usable = [item for item in records if item[2] and item[3]]
    if not usable:
        return None
    priority, _weight, target, port = sorted(usable, key=lambda item: (item[0], -item[1], item[2]))[
        0
    ]
    return target.rstrip("."), port


# ---------------------------------------------------------------- 查询


def _split_nameservers(text: str) -> list[str]:
    """`NameServer` 这类值可能是逗号或空格分隔的一串地址。"""
    out = []
    for part in (text or "").replace(",", " ").split():
        try:
            ipaddress.ip_address(part)
        except ValueError:
            continue
        out.append(part)
    return out


def _posix_nameservers() -> list[str]:
    try:
        with open("/etc/resolv.conf", encoding="utf-8", errors="replace") as stream:
            lines = stream.readlines()
    except OSError:
        return []
    servers = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            servers.extend(_split_nameservers(parts[1]))
    return servers


def _windows_nameservers() -> list[str]:
    """Windows 的 DNS 地址在注册表里，每块网卡一个键。"""
    try:
        import winreg
    except ImportError:
        return []
    base = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"
    servers: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, index)) as iface:
                        for value_name in ("NameServer", "DhcpNameServer"):
                            try:
                                value, _kind = winreg.QueryValueEx(iface, value_name)
                            except OSError:
                                continue
                            servers.extend(_split_nameservers(str(value or "")))
                except OSError:
                    continue
    except OSError:
        return []
    return servers


def nameservers() -> list[str]:
    """优先用环境变量（调试/容器里有用），否则读系统的。"""
    override = os.environ.get("MCL_DNS_SERVER", "")
    if override.strip():
        found = _split_nameservers(override)
        if found:
            return found
    return _windows_nameservers() if os.name == "nt" else _posix_nameservers()


def _udp_exchange(server: str, packet: bytes, timeout: float) -> bytes:
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        data, _addr = sock.recvfrom(4096)
    return data


def _tcp_exchange(server: str, packet: bytes, timeout: float) -> bytes:
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect((server, 53))
        sock.sendall(struct.pack(">H", len(packet)) + packet)
        head = _read_exactly(sock, 2)
        length = struct.unpack(">H", head)[0]
        return _read_exactly(sock, length)


def _read_exactly(sock: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise SrvError("DNS over TCP 提前断开")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _query(server: str, host: str, timeout: float) -> list[tuple[int, int, str, int]]:
    ident = int.from_bytes(os.urandom(2), "big")
    packet = build_query(host, ident)
    data = _udp_exchange(server, packet, timeout)
    if len(data) >= 4 and struct.unpack(">H", data[2:4])[0] & 0x0200:
        data = _tcp_exchange(server, packet, timeout)  # 被截断了，走 TCP 重来
    return parse_response(data, ident)


def resolve(host: str, timeout: float = DEFAULT_TIMEOUT) -> Optional[tuple[str, int]]:
    """查 `_minecraft._tcp.<host>`。查到返回 (target, port)，否则 None。"""
    key = (host or "").strip().rstrip(".").lower()
    if not key or is_ip(key):
        return None

    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    result: Optional[tuple[str, int]] = None
    try:
        servers = nameservers()
    except OSError:  # 读系统 DNS 配置失败（注册表权限之类）就当没有 SRV
        servers = []
    for server in servers:
        try:
            records = _query(server, key, timeout)
        except (OSError, SrvError):
            continue
        result = pick(records)
        break

    with _cache_lock:
        if len(_cache) > 256:
            _cache.clear()
        # 查不到只记 60 秒：DNS 临时抽风不该让服务器离线一小时
        _cache[key] = (now + (MAX_CACHE_SECONDS if result else 60), result)
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
