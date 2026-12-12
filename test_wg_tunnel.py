import base64
import unittest
from unittest.mock import MagicMock, patch

import wg_tunnel


SAMPLE_CONF = """[Interface]
PrivateKey = AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=
Address = 10.2.0.2/32
DNS = 10.2.0.1

[Peer]
PublicKey = BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = 185.252.220.146:51820
PersistentKeepalive = 25
"""


class TestWgTunnel(unittest.TestCase):
    def test_decode_plain_replaces_dns_and_adds_socks5(self):
        out = wg_tunnel._decode_wg_config(SAMPLE_CONF)
        self.assertIn("DNS = 1.1.1.1", out)
        self.assertNotIn("10.2.0.1", out)
        self.assertIn("[Socks5]", out)
        self.assertIn("BindAddress = 127.0.0.1:10808", out)

    def test_decode_escaped_newlines(self):
        escaped = SAMPLE_CONF.replace("\n", "\\n")
        out = wg_tunnel._decode_wg_config(escaped)
        self.assertIn("[Interface]", out)
        self.assertIn("[Socks5]", out)

    def test_decode_base64(self):
        b64 = base64.b64encode(SAMPLE_CONF.encode("utf-8")).decode("ascii")
        out = wg_tunnel._decode_wg_config(b64)
        self.assertIn("[Interface]", out)
        self.assertIn("DNS = 1.1.1.1", out)

    def test_decode_invalid_returns_empty(self):
        self.assertEqual(wg_tunnel._decode_wg_config("not a wireguard config"), "")
        self.assertEqual(wg_tunnel._decode_wg_config(""), "")

    def test_ensure_empty_env_returns_empty(self):
        with patch.dict("os.environ", {"WG_CONFIG": ""}, clear=False):
            self.assertEqual(wg_tunnel.ensure_wg_socks_proxy(), "")

    def test_ensure_starts_wireproxy_when_env_set(self):
        wg_tunnel._ACTIVE_PROXY_URL = ""
        wg_tunnel._WG_PROC = None
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        with (
            patch.dict("os.environ", {"WG_CONFIG": SAMPLE_CONF}, clear=False),
            patch("wg_tunnel._ensure_wireproxy_binary", return_value=MagicMock()),
            patch("wg_tunnel.subprocess.Popen", return_value=fake_proc) as mock_popen,
            patch("wg_tunnel._is_port_open", side_effect=[True]),
        ):
            url = wg_tunnel.ensure_wg_socks_proxy()
        self.assertEqual(url, "socks5h://127.0.0.1:10808")
        mock_popen.assert_called_once()
        wg_tunnel._ACTIVE_PROXY_URL = ""
        wg_tunnel._WG_PROC = None


if __name__ == "__main__":
    unittest.main()
