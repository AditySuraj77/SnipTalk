import gzip
import io
import json
import socket
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import web_search


class _FakeUrlopenResp:
    def __init__(self, body: bytes, content_encoding: str = ""):
        self._buf = io.BytesIO(body)
        self.headers = {"Content-Encoding": content_encoding} if content_encoding else {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestWebSearch(unittest.TestCase):
    def setUp(self):
        with web_search._CACHE_LOCK:
            web_search._SEARCH_CACHE.clear()

    def tearDown(self):
        with web_search._CACHE_LOCK:
            web_search._SEARCH_CACHE.clear()

    def test_empty_and_invalid_queries(self):
        for bad in ("", "   ", None, 123):
            res = web_search.search_web(bad)  # type: ignore[arg-type]
            self.assertEqual(res["source"], "untrusted_web_search")
            self.assertIn("error", res)

    def test_resolve_category_routing(self):
        self.assertEqual(web_search.resolve_category("Windows 0x80070005 error"), "troubleshooting")
        self.assertEqual(web_search.resolve_category("PyQt6 QThread crash fix"), "troubleshooting")
        self.assertEqual(web_search.resolve_category("NVIDIA stock price today"), "news")
        self.assertEqual(web_search.resolve_category("Python 3.13 release"), "news")
        self.assertEqual(web_search.resolve_category("who invented python"), "general")
        self.assertEqual(web_search.resolve_category("anything", category="news"), "news")

    @patch("web_search.extract_webpage", return_value={"content": ""})
    @patch("web_search.urllib.request.urlopen")
    @patch("web_search.Bing")
    @patch("web_search.DDGS")
    def test_search_clamps_max_results_and_truncates_snippets(
        self, mock_ddgs_cls, mock_bing_cls, mock_urlopen, _mock_extract
    ):
        mock_urlopen.side_effect = RuntimeError("skip external apis")
        mock_bing_cls.return_value.search.return_value = [
            SimpleNamespace(title="A" * 250, href="https://example.com/1", body="B" * 600)
            for _ in range(7)
        ]

        res_low = web_search.search_web("how does asyncio work", max_results=0, category="general")
        self.assertEqual(len(res_low["results"]), 1)

        with web_search._CACHE_LOCK:
            web_search._SEARCH_CACHE.clear()

        res_high = web_search.search_web("how does asyncio work", max_results=10, category="general")
        self.assertEqual(len(res_high["results"]), 5)
        self.assertEqual(len(res_high["results"][0]["title"]), 200)
        self.assertEqual(len(res_high["results"][0]["snippet"]), 400)
        mock_ddgs_cls.assert_not_called()

    @patch("web_search.urllib.request.urlopen")
    @patch("web_search.Bing")
    @patch("web_search.DDGS")
    def test_search_handles_exception_gracefully(self, mock_ddgs_cls, mock_bing_cls, mock_urlopen):
        mock_urlopen.side_effect = RuntimeError("api down")
        mock_bing_cls.return_value.search.side_effect = RuntimeError("bing blocked")
        mock_ddgs_cls.return_value.news.side_effect = RuntimeError("news unavailable")
        mock_ddgs_cls.return_value.text.side_effect = RuntimeError("rate limited")
        res = web_search.search_web("python 3.13")
        self.assertEqual(res["source"], "untrusted_web_search")
        self.assertIn("error", res)

    @patch("web_search.extract_webpage", return_value={"content": ""})
    @patch("web_search.urllib.request.urlopen")
    @patch("web_search.Bing")
    @patch("web_search.DDGS")
    def test_search_falls_back_to_news_then_ddgs_text(
        self, mock_ddgs_cls, mock_bing_cls, mock_urlopen, _mock_extract
    ):
        mock_urlopen.side_effect = RuntimeError("rss unavailable")
        mock_bing_cls.return_value.search.side_effect = RuntimeError("bing error")
        mock_ddgs_cls.return_value.news.return_value = [
            {"title": "News Title", "url": "https://news.example.com/1", "body": "Latest price update"}
        ]

        res_news = web_search.search_web("alphabet stock")
        self.assertEqual(len(res_news["results"]), 1)
        self.assertEqual(res_news["results"][0]["url"], "https://news.example.com/1")
        self.assertEqual(res_news["results"][0]["snippet"], "Latest price update")

        with web_search._CACHE_LOCK:
            web_search._SEARCH_CACHE.clear()

        mock_ddgs_cls.return_value.news.return_value = []
        mock_ddgs_cls.return_value.text.return_value = [
            {"title": "", "href": "https://skip.me", "body": "empty title skipped"},
            {"title": "Text Title", "href": "https://example.com/text", "body": "Text body"},
        ]
        res_text = web_search.search_web("alphabet stock")
        self.assertEqual(len(res_text["results"]), 1)
        self.assertEqual(res_text["results"][0]["title"], "Text Title")
        self.assertEqual(res_text["results"][0]["url"], "https://example.com/text")

    @patch("web_search.extract_webpage")
    @patch("web_search.Bing")
    @patch("web_search.urllib.request.urlopen")
    def test_troubleshooting_merges_stackexchange_accepted_answer_github_and_auto_enrich(
        self, mock_urlopen, mock_bing_cls, mock_extract
    ):
        se_search_json = json.dumps({
            "items": [{
                "title": "Fix 0x80070005 in Windows",
                "link": "https://superuser.com/questions/123",
                "accepted_answer_id": 456,
                "body": "<p>Question details</p>",
            }]
        }).encode("utf-8")
        se_ans_json = gzip.compress(json.dumps({
            "items": [{
                "answer_id": 456,
                "body": "<p>Run installer as Administrator and reset permissions.</p>",
            }]
        }).encode("utf-8"))
        gh_json = json.dumps({
            "items": [{
                "title": "Installer fails 0x80070005",
                "html_url": "https://github.com/org/repo/issues/99",
                "body": "Workaround: disable controlled folder access.",
            }]
        }).encode("utf-8")

        def fake_urlopen(req, timeout=4.0):
            u = req.full_url
            if "api.stackexchange.com/2.3/search" in u and "site=superuser" in u:
                return _FakeUrlopenResp(se_search_json)
            if "api.stackexchange.com/2.3/answers/456" in u and "site=superuser" in u:
                return _FakeUrlopenResp(se_ans_json, content_encoding="gzip")
            if "api.stackexchange.com/2.3/search" in u and "site=stackoverflow" in u:
                return _FakeUrlopenResp(b'{"items": []}')
            if "api.github.com/search/issues" in u:
                return _FakeUrlopenResp(gh_json)
            raise AssertionError(f"Unexpected URL: {u}")

        mock_urlopen.side_effect = fake_urlopen
        mock_bing_cls.return_value.search.return_value = [
            SimpleNamespace(title="MS Docs", href="https://learn.microsoft.com/fix", body="Docs snippet")
        ]
        mock_extract.side_effect = lambda url, timeout_s=4.5: {
            "content": f"Extracted fix content from {url}"
        }

        res = web_search.search_web("Windows installer 0x80070005 error")
        self.assertEqual(res["category"], "troubleshooting")
        urls = [r["url"] for r in res["results"]]
        self.assertIn("https://superuser.com/questions/123", urls)
        self.assertIn("https://learn.microsoft.com/fix", urls)
        self.assertIn("https://github.com/org/repo/issues/99", urls)

        se_item = next(r for r in res["results"] if "superuser" in r["url"])
        self.assertIn("Run installer as Administrator", se_item["page_excerpt"])
        ms_item = next(r for r in res["results"] if "learn.microsoft.com" in r["url"])
        self.assertIn("Extracted fix content", ms_item["page_excerpt"])

    @patch("web_search.Bing")
    @patch("web_search.urllib.request.urlopen")
    def test_google_news_rss_and_xml_doctype_rejection(self, mock_urlopen, mock_bing_cls):
        mock_bing_cls.return_value.search.return_value = []
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel><item>
            <title>Python 3.13.1 Released</title>
            <link>https://news.google.com/rss/articles/CBMiTest</link>
            <pubDate>Thu, 26 Nov 2026</pubDate>
            <description>&lt;p&gt;Bugfix release.&lt;/p&gt;</description>
        </item></channel></rss>"""
        mock_urlopen.return_value = _FakeUrlopenResp(rss_xml)

        res = web_search.search_web("Python 3.13 release", category="news")
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["title"], "Python 3.13.1 Released")
        self.assertNotIn("skip_enrich", res["results"][0])

        # Verify DOCTYPE rejection even after >1KB whitespace
        evil_xml = (b" " * 1500) + b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss/>'
        with self.assertRaises(ValueError):
            web_search._reject_unsafe_xml(evil_xml)

    @patch("web_search.extract_webpage", return_value={"content": ""})
    @patch("web_search.Bing")
    def test_search_cache_deepcopy_isolation(self, mock_bing_cls, _mock_extract):
        mock_bing_cls.return_value.search.return_value = [
            SimpleNamespace(title="Cached Title", href="https://example.com/c", body="Cached body")
        ]
        r1 = web_search.search_web("who invented python", category="general")
        r1["results"][0]["title"] = "MUTATED"
        r2 = web_search.search_web("who invented python", category="general")
        self.assertTrue(r2.get("cached"))
        self.assertEqual(r2["results"][0]["title"], "Cached Title")
        self.assertEqual(mock_bing_cls.return_value.search.call_count, 1)

    @patch("web_search.socket.getaddrinfo")
    def test_ssrf_blocks_local_private_and_ipv6_mapped_addresses(self, mock_gai):
        for blocked_url in (
            "file:///etc/passwd",
            "ftp://example.com/file",
            "http://localhost/admin",
            "http://localhost./admin",
            "http://sub.localhost/test",
            "http://printer.local/",
        ):
            res = web_search.extract_webpage(blocked_url)
            self.assertIn("error", res, msg=f"Expected block for {blocked_url}")

        for bad_ip in ("127.0.0.1", "169.254.169.254", "192.168.1.10", "10.0.0.1", "::ffff:127.0.0.1"):
            mock_gai.return_value = [(socket.AF_INET6 if ":" in bad_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
            res = web_search.extract_webpage("https://evil.example.com/secret")
            self.assertIn("error", res, msg=f"Expected SSRF block for {bad_ip}")

    @patch("web_search._PinnedHTTPSConnection")
    @patch("web_search.socket.getaddrinfo")
    def test_extract_webpage_blocks_https_to_http_downgrade_and_localhost_redirect(
        self, mock_gai, mock_https_cls
    ):
        mock_gai.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        redirect_resp = MagicMock()
        redirect_resp.status = 302
        redirect_resp.getheader.side_effect = lambda h, d=None: "http://127.0.0.1:8080/internal" if h == "Location" else d

        conn = MagicMock()
        conn.getresponse.return_value = redirect_resp
        mock_https_cls.return_value = conn

        res = web_search.extract_webpage("https://public.example.com/start")
        self.assertIn("error", res)
        self.assertIn("downgrade", res["error"].lower())

    @patch("web_search._PinnedHTTPConnection")
    @patch("web_search.socket.getaddrinfo")
    def test_pinned_http_connection_non_default_port_and_ipv6_host_header_and_empty_ct(
        self, mock_gai, mock_http_cls
    ):
        mock_gai.return_value = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:4860:4860::8888", 8080))]

        resp = MagicMock()
        resp.status = 200
        resp.getheader.side_effect = lambda h, d=None: "" if h == "Content-Type" else d
        conn = MagicMock()
        conn.getresponse.return_value = resp
        mock_http_cls.return_value = conn

        res = web_search.extract_webpage("http://[2001:4860:4860::8888]:8080/status")
        # Empty Content-Type must be rejected, and Host header must bracket IPv6 + port
        self.assertIn("Unsupported Content-Type", res["error"])
        req_headers = conn.request.call_args[1]["headers"]
        self.assertEqual(req_headers["Host"], "[2001:4860:4860::8888]:8080")

    @patch("web_search._PinnedHTTPSConnection")
    @patch("web_search.socket.getaddrinfo")
    def test_extract_webpage_prioritizes_main_and_skips_nav_header_footer(self, mock_gai, mock_https_cls):
        mock_gai.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        main_body = "Real debugging answer content. " * 10
        html_bytes = (
            f"<html><head><script>secret()</script></head>"
            f"<body><header>Promo Banner</header><nav>Menu Links</nav>"
            f"<main>{main_body}</main><footer>Copyright</footer></body></html>"
        ).encode("utf-8")

        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.getheader.side_effect = lambda h, d=None: "text/html; charset=utf-8" if h == "Content-Type" else d
        buf = io.BytesIO(html_bytes)
        ok_resp.read.side_effect = buf.read

        conn = MagicMock()
        conn.getresponse.return_value = ok_resp
        mock_https_cls.return_value = conn

        res = web_search.extract_webpage("https://public.example.com/docs")
        self.assertNotIn("Promo Banner", res["content"])
        self.assertNotIn("Menu Links", res["content"])
        self.assertNotIn("Copyright", res["content"])
        self.assertIn("Real debugging answer content", res["content"])

    @patch("web_search._PinnedHTTPSConnection")
    @patch("web_search.socket.getaddrinfo")
    def test_extract_webpage_caps_redirects_and_streaming_512kb(self, mock_gai, mock_https_cls):
        mock_gai.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        loop_resp = MagicMock()
        loop_resp.status = 302
        loop_resp.getheader.side_effect = lambda h, d=None: "/relative-next" if h == "Location" else d
        conn = MagicMock()
        conn.getresponse.return_value = loop_resp
        mock_https_cls.return_value = conn

        res_loop = web_search.extract_webpage("https://public.example.com/loop")
        self.assertEqual(res_loop["error"], "Too many redirects")

        huge_payload = b"A" * (web_search.MAX_WEBPAGE_BYTES + 100_000)
        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.getheader.side_effect = lambda h, d=None: "text/plain" if h == "Content-Type" else d
        pos = {"idx": 0}

        def read_chunk(n):
            start = pos["idx"]
            chunk = huge_payload[start:start + n]
            pos["idx"] += len(chunk)
            return chunk

        ok_resp.read.side_effect = read_chunk
        conn.getresponse.return_value = ok_resp

        res = web_search.extract_webpage("https://public.example.com/huge.txt")
        self.assertEqual(pos["idx"], web_search.MAX_WEBPAGE_BYTES)
        self.assertEqual(len(res["content"]), web_search.MAX_WEBPAGE_CHARS)
        self.assertTrue(res["truncated"])

    def test_read_capped_body_enforces_deadline(self):
        resp = MagicMock()
        resp.read.return_value = b"data"
        with self.assertRaises(TimeoutError):
            web_search._read_capped_body(resp, 1024, deadline=time.monotonic() - 0.1)


if __name__ == "__main__":
    unittest.main()
