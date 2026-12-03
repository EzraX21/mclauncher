"""DNS SRV 解析的测试：报文都是本地手工构造的，不联网。"""

import socket
import struct
import threading
import unittest

from mcl import servers, srv


def name_bytes(name: str) -> bytes:
    """测试自己的域名编码，不复用被测代码。"""
    out = b""
    for label in name.rstrip(".").split("."):
        out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def srv_response(
    question: str, records, flags: int = 0x8180, answer_type: int = srv.SRV_TYPE, ident: int = 0
) -> bytes:
    """拼一个 SRV 响应。records 是 [(priority, weight, port, target)]。"""
    question_part = name_bytes(question) + struct.pack(">HH", srv.SRV_TYPE, srv.DNS_CLASS_IN)
    answers = b""
    for priority, weight, port, target in records:
        # 允许直接塞压缩指针
        target_part = target if isinstance(target, bytes) else name_bytes(target)
        rdata = struct.pack(">HHH", priority, weight, port) + target_part
        answers += (
            b"\xc0\x0c"
            + struct.pack(">HHIH", answer_type, srv.DNS_CLASS_IN, 300, len(rdata))
            + rdata
        )
    return struct.pack(">HHHHHH", ident, flags, 1, len(records), 0, 0) + question_part + answers


class FakeResolver:
    """替换掉真实的 UDP/TCP 交换，记录被查了什么。"""

    def __init__(self, response_factory=None):
        self.calls = []
        self.response_factory = response_factory

    def udp(self, server, packet, timeout):
        ident = struct.unpack(">H", packet[:2])[0]
        host = packet[12:].split(b"\x00")[0]
        self.calls.append(("udp", server, host))
        return self.response_factory(ident)

    def tcp(self, server, packet, timeout):
        ident = struct.unpack(">H", packet[:2])[0]
        self.calls.append(("tcp", server))
        return self.response_factory(ident)


class QueryBytesTests(unittest.TestCase):
    def test_build_query_is_a_well_formed_srv_question(self):
        packet = srv.build_query("Example.COM.", 0x1234)
        expected = (
            struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
            + name_bytes("_minecraft._tcp.example.com")
            + struct.pack(">HH", 33, 1)
        )
        self.assertEqual(packet, expected)

    def test_service_name_normalises_input(self):
        self.assertEqual(srv.service_name(" MC.Example.COM. "), "_minecraft._tcp.mc.example.com")


class ParseTests(unittest.TestCase):
    def test_reads_priority_weight_target_port(self):
        data = srv_response("_minecraft._tcp.example.com", [(0, 5, 25566, "play.example.com")])
        records = srv.parse_response(data, ident=0)
        self.assertEqual(records, [(0, 5, "play.example.com", 25566)])

    def test_target_may_use_a_compression_pointer(self):
        """SRV 的 target 常被压缩，只读 rdata 长度以内会读错。"""
        data = srv_response("_minecraft._tcp.example.com", [(0, 5, 25566, b"\xc0\x0c")])
        records = srv.parse_response(data, ident=0)
        self.assertEqual(records, [(0, 5, "_minecraft._tcp.example.com", 25566)])

    def test_pointer_loop_is_rejected_not_hung(self):
        # 答案名指向自己：必须报错而不是死循环
        body = bytearray(struct.pack(">HHHHHH", 0, 0x8180, 0, 1, 0, 0))
        body += name_bytes("x.example.com") + struct.pack(">HH", 33, 1)
        body += b"\xc0\x1f"  # 答案名指向自己（偏移 31）
        with self.assertRaises(srv.SrvError):
            srv.parse_response(bytes(body), 0)

    def test_mismatched_id_is_rejected(self):
        data = srv_response(
            "_minecraft._tcp.example.com", [(0, 5, 25565, "a.example.com")], ident=7
        )
        with self.assertRaises(srv.SrvError):
            srv.parse_response(data, ident=8)

    def test_error_rcode_is_rejected(self):
        data = srv_response("_minecraft._tcp.example.com", [], flags=0x8183)  # NXDOMAIN
        with self.assertRaises(srv.SrvError):
            srv.parse_response(data, 0)

    def test_non_srv_answer_is_ignored(self):
        data = srv_response(
            "_minecraft._tcp.example.com", [(0, 5, 25565, "a.example.com")], answer_type=5
        )  # CNAME
        self.assertEqual(srv.parse_response(data, 0), [])

    def test_no_answer_is_empty_list(self):
        data = srv_response("_minecraft._tcp.example.com", [])
        self.assertEqual(srv.parse_response(data, 0), [])


class PickTests(unittest.TestCase):
    def test_lowest_priority_wins(self):
        records = [(20, 100, "slow.example.com", 25565), (10, 0, "fast.example.com", 25566)]
        self.assertEqual(srv.pick(records), ("fast.example.com", 25566))

    def test_highest_weight_wins_on_tie(self):
        records = [(0, 1, "light.example.com", 25565), (0, 50, "heavy.example.com", 25566)]
        self.assertEqual(srv.pick(records), ("heavy.example.com", 25566))

    def test_target_with_trailing_dot_is_cleaned(self):
        self.assertEqual(
            srv.pick([(0, 0, "play.example.com.", 25565)]), ("play.example.com", 25565)
        )

    def test_empty_or_portless_records_are_ignored(self):
        self.assertIsNone(srv.pick([]))
        self.assertIsNone(srv.pick([(0, 0, "", 25565)]))
        self.assertIsNone(srv.pick([(0, 0, "a.example.com", 0)]))


class ResolveTests(unittest.TestCase):
    def setUp(self):
        srv.clear_cache()
        self.fake = FakeResolver()
        self._orig = (srv._udp_exchange, srv._tcp_exchange, srv.nameservers)
        srv._udp_exchange = self.fake.udp
        srv._tcp_exchange = self.fake.tcp
        srv.nameservers = lambda: ["192.0.2.1"]

    def tearDown(self):
        srv._udp_exchange, srv._tcp_exchange, srv.nameservers = self._orig
        srv.clear_cache()

    def test_resolves_minecraft_service(self):
        question = srv.service_name("example.com")
        self.fake.response_factory = lambda ident: srv_response(
            question, [(0, 0, 25566, "play.example.com")], ident=ident
        )
        self.assertEqual(srv.resolve("example.com"), ("play.example.com", 25566))
        self.assertEqual(
            self.fake.calls, [("udp", "192.0.2.1", b"\x0a_minecraft\x04_tcp\x07example\x03com")]
        )

    def test_result_is_cached_and_clear_cache_resets_it(self):
        question = srv.service_name("example.com")
        self.fake.response_factory = lambda ident: srv_response(
            question, [(0, 0, 25566, "play.example.com")], ident=ident
        )
        srv.resolve("example.com")
        srv.resolve("example.com")
        self.assertEqual(len(self.fake.calls), 1)
        srv.clear_cache()
        srv.resolve("example.com")
        self.assertEqual(len(self.fake.calls), 2)

    def test_truncated_udp_answer_retries_over_tcp(self):
        question = srv.service_name("example.com")

        def factory(ident):
            return srv_response(
                question, [(0, 0, 25566, "play.example.com")], flags=0x8380, ident=ident
            )  # TC + RD + QR

        self.fake.response_factory = factory
        self.assertEqual(srv.resolve("example.com"), ("play.example.com", 25566))
        self.assertEqual([call[0] for call in self.fake.calls], ["udp", "tcp"])

    def test_missing_record_is_none(self):
        self.fake.response_factory = lambda ident: srv_response(
            srv.service_name("example.com"), [], ident=ident
        )
        self.assertIsNone(srv.resolve("example.com"))

    def test_dns_error_is_none_not_exception(self):
        self.fake.response_factory = lambda ident: srv_response(
            srv.service_name("example.com"), [], flags=0x8183, ident=ident
        )  # NXDOMAIN
        self.assertIsNone(srv.resolve("example.com"))

    def test_network_failure_is_none_not_exception(self):
        def boom(server, packet, timeout):
            raise TimeoutError("no dns here")

        srv._udp_exchange = boom
        self.assertIsNone(srv.resolve("example.com"))

    def test_ip_literals_are_not_queried(self):
        self.assertIsNone(srv.resolve("127.0.0.1"))
        self.assertIsNone(srv.resolve("::1"))
        self.assertEqual(self.fake.calls, [])

    def test_empty_host_is_not_queried(self):
        self.assertIsNone(srv.resolve("   "))
        self.assertEqual(self.fake.calls, [])


class NameserverTests(unittest.TestCase):
    def test_split_filters_junk_and_accepts_lists(self):
        self.assertEqual(
            srv._split_nameservers("1.1.1.1, 8.8.8.8 2001:4860:4860::8888 bogus"),
            ["1.1.1.1", "8.8.8.8", "2001:4860:4860::8888"],
        )

    def test_nameservers_returns_list_without_raising(self):
        self.assertIsInstance(srv.nameservers(), list)

    def test_env_override_wins(self):
        import os

        old = os.environ.get("MCL_DNS_SERVER")
        os.environ["MCL_DNS_SERVER"] = "192.0.2.53"
        try:
            self.assertEqual(srv.nameservers(), ["192.0.2.53"])
        finally:
            if old is None:
                os.environ.pop("MCL_DNS_SERVER", None)
            else:
                os.environ["MCL_DNS_SERVER"] = old


class FakeStatusServer(threading.Thread):
    """假 Minecraft 服务器，只记下握手包里写的地址。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.handshake = b""
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(5)
        self.port = self.sock.getsockname()[1]

    def run(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            self.handshake = _read_packet(conn.makefile("rb"))
            body = b"\x00" + _pack_string('{"description":"srv ok","players":{"online":1,"max":2}}')
            conn.sendall(_pack_varint(len(body)) + body)

    def close(self):
        self.sock.close()


def _pack_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        out.append(chunk | 0x80 if value else chunk)
        if not value:
            return bytes(out)


def _pack_string(text: str) -> bytes:
    raw = text.encode()
    return _pack_varint(len(raw)) + raw


def _read_packet(stream) -> bytes:
    result = 0
    shift = 0
    while True:
        chunk = stream.read(1)
        if not chunk:
            raise EOFError
        byte = chunk[0]
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    return stream.read(result)


class StatusUsesSrvTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeStatusServer()
        self.fake.start()
        self._orig_resolve = srv.resolve
        srv.resolve = lambda host, timeout=None: ("127.0.0.1", self.fake.port)

    def tearDown(self):
        srv.resolve = self._orig_resolve
        self.fake.close()

    def test_ping_connects_to_resolved_port_but_keeps_typed_address(self):
        result = servers.status("srvexample.com", timeout=3)
        self.assertTrue(result["online"], result.get("error"))
        self.assertEqual(result["players"], {"online": 1, "max": 2})
        # 握手包里是用户填的域名和默认端口，不是解析出来的目标
        self.assertIn(b"srvexample.com", self.fake.handshake)
        self.assertIn(b"\x63\xdd", self.fake.handshake)  # 25565


if __name__ == "__main__":
    unittest.main()
