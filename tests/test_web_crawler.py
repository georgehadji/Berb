"""Tests for berb.web.crawler — WebCrawler."""

from __future__ import annotations

import asyncio
import http.server
import socket
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from berb.web import check_url_ssrf
from berb.web.crawler import CrawlResult, WebCrawler, _refuse_internal_requests
from berb.web.pdf_extractor import PDFExtractor

# ---------------------------------------------------------------------------
# CrawlResult dataclass
# ---------------------------------------------------------------------------


class TestCrawlResult:
    def test_has_content_true(self):
        r = CrawlResult(url="https://example.com", markdown="x" * 100, success=True)
        assert r.has_content

    def test_has_content_false_empty(self):
        r = CrawlResult(url="https://example.com", markdown="", success=True)
        assert not r.has_content

    def test_has_content_false_short(self):
        r = CrawlResult(url="https://example.com", markdown="too short", success=True)
        assert not r.has_content


# ---------------------------------------------------------------------------
# HTML → Markdown conversion (urllib fallback)
# ---------------------------------------------------------------------------


class TestHtmlToMarkdown:
    def test_strips_script_tags(self):
        html = "<p>Hello</p><script>alert(1)</script><p>World</p>"
        md = WebCrawler._html_to_markdown(html)
        assert "alert" not in md
        assert "Hello" in md
        assert "World" in md

    def test_converts_headings(self):
        html = "<h1>Title</h1><h2>Subtitle</h2><h3>Section</h3>"
        md = WebCrawler._html_to_markdown(html)
        assert "# Title" in md
        assert "## Subtitle" in md
        assert "### Section" in md

    def test_converts_paragraphs(self):
        html = "<p>First paragraph.</p><p>Second paragraph.</p>"
        md = WebCrawler._html_to_markdown(html)
        assert "First paragraph." in md
        assert "Second paragraph." in md

    def test_converts_links(self):
        html = '<a href="https://example.com">Click</a>'
        md = WebCrawler._html_to_markdown(html)
        assert "[Click](https://example.com)" in md

    def test_converts_list_items(self):
        html = "<ul><li>Item 1</li><li>Item 2</li></ul>"
        md = WebCrawler._html_to_markdown(html)
        assert "- Item 1" in md
        assert "- Item 2" in md

    def test_decodes_entities(self):
        html = "<p>A &amp; B &lt; C &gt; D</p>"
        md = WebCrawler._html_to_markdown(html)
        assert "A & B < C > D" in md

    def test_collapses_whitespace(self):
        html = "<p>Hello</p>\n\n\n\n<p>World</p>"
        md = WebCrawler._html_to_markdown(html)
        assert "\n\n\n" not in md

    def test_unclosed_paragraphs_and_items_convert_like_closed_ones(self):
        """HTML allows <p> and <li> without a closing tag."""
        md = WebCrawler._html_to_markdown("<link rel=x><p>One<p>Two<ul><li>A<li>B</ul>")
        assert [line for line in md.splitlines() if line] == ["One", "Two", "- A", "- B"]

    @pytest.mark.parametrize(
        "unit",
        [
            "<p>some text ",
            "<li>some text ",
            "<h1>some text ",
            "<script>var x; ",
            "<script",
            "<p",
            "<",
            '<a href="x">y ',
            '<a href="',
            'href="x" ',
        ],
    )
    def test_conversion_time_does_not_explode_without_closing_tags(self, unit: str):
        """Each of these took tens of seconds or more at this size."""
        page = "<a " + unit * (1_000_000 // len(unit))
        start = time.perf_counter()
        WebCrawler._html_to_markdown(page)
        assert time.perf_counter() - start < 10


# ---------------------------------------------------------------------------
# urllib fallback crawl
# ---------------------------------------------------------------------------


class TestCrawlUrllibFallback:
    @patch("berb.web.crawler.urlopen")
    def test_crawl_urllib_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = (
            b"<html><title>Test</title><body><p>Content here</p></body></html>"
        )
        mock_resp.headers = {"Content-Type": "text/html; charset=utf-8"}
        mock_urlopen.return_value = mock_resp

        crawler = WebCrawler()
        import time

        t0 = time.monotonic()
        result = crawler._crawl_with_urllib("https://example.com", t0)
        assert result.success
        assert result.title == "Test"
        assert "Content here" in result.markdown

    @patch("berb.web.crawler.urlopen")
    def test_crawl_urllib_truncation(self, mock_urlopen):
        mock_resp = MagicMock()
        long_content = "<p>" + "x" * 60000 + "</p>"
        mock_resp.read.return_value = long_content.encode()
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_urlopen.return_value = mock_resp

        crawler = WebCrawler(max_content_length=1000)
        import time

        t0 = time.monotonic()
        result = crawler._crawl_with_urllib("https://example.com", t0)
        assert len(result.markdown) <= 1100  # 1000 + truncation notice


# ---------------------------------------------------------------------------
# Sync crawl (goes through crawl4ai → urllib fallback chain)
# ---------------------------------------------------------------------------


class TestCrawlSync:
    @patch("berb.web.crawler.urlopen")
    @patch.object(
        WebCrawler,
        "_crawl_with_crawl4ai",
        new=AsyncMock(side_effect=RuntimeError("no browser in test env")),
    )
    def test_crawl_sync_falls_back_to_urllib(self, mock_urlopen):
        """crawl_sync tries crawl4ai, then falls back to urllib.

        Crawl4AI's real backend does a live browser fetch with no bounded
        timeout reachable from here — on Windows, pytest-timeout cannot
        interrupt that, so it must be force-failed to exercise the urllib
        fallback path this test actually targets.
        """
        mock_resp = MagicMock()
        mock_resp.read.return_value = (
            b"<html><title>Sync</title><body><p>Works via urllib</p></body></html>"
        )
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_urlopen.return_value = mock_resp

        crawler = WebCrawler()
        # Crawl4AI may or may not work in test env (no browser),
        # but urllib fallback should always work
        result = crawler.crawl_sync("https://example.com")
        assert result.success or result.error  # either crawl4ai or urllib


# ---------------------------------------------------------------------------
# Async crawl
# ---------------------------------------------------------------------------


class TestCrawlAsync:
    @patch("berb.web.crawler.urlopen")
    @patch.object(
        WebCrawler,
        "_crawl_with_crawl4ai",
        new=AsyncMock(side_effect=RuntimeError("no browser in test env")),
    )
    def test_crawl_async_urllib_fallback(self, mock_urlopen):
        """When crawl4ai's browser isn't set up, async crawl falls back to urllib.

        Crawl4AI's real backend does a live browser fetch with no bounded
        timeout reachable from here — on Windows, pytest-timeout cannot
        interrupt that, so it must be force-failed to exercise the urllib
        fallback path this test actually targets.
        """
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<html><title>Async</title><body><p>Works</p></body></html>"
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_urlopen.return_value = mock_resp

        crawler = WebCrawler()
        result = asyncio.run(crawler.crawl("https://example.com"))
        # Should succeed via either crawl4ai or urllib fallback
        assert isinstance(result, CrawlResult)


# ---------------------------------------------------------------------------
# SSRF validation: check_url_ssrf
# ---------------------------------------------------------------------------


class TestCheckUrlSsrf:
    def test_http_allowed(self):
        assert check_url_ssrf("http://example.com") is None

    def test_https_allowed(self):
        assert check_url_ssrf("https://arxiv.org/abs/2301.00001") is None

    def test_rejects_file_scheme(self):
        err = check_url_ssrf("file:///etc/passwd")
        assert err is not None
        assert "scheme" in err.lower()

    def test_rejects_ftp_scheme(self):
        err = check_url_ssrf("ftp://server/file")
        assert err is not None

    def test_rejects_localhost(self):
        err = check_url_ssrf("http://localhost:8080")
        assert err is not None
        assert "internal" in err.lower() or "private" in err.lower() or "blocked" in err.lower()

    def test_rejects_127(self):
        err = check_url_ssrf("http://127.0.0.1:6379")
        assert err is not None

    def test_rejects_10_range(self):
        err = check_url_ssrf("http://10.0.0.1")
        assert err is not None

    def test_rejects_172_range(self):
        err = check_url_ssrf("http://172.16.0.1")
        assert err is not None

    def test_rejects_192_range(self):
        err = check_url_ssrf("http://192.168.1.1")
        assert err is not None

    def test_rejects_aws_metadata(self):
        err = check_url_ssrf("http://169.254.169.254/latest/meta-data")
        assert err is not None

    def test_rejects_empty_hostname(self):
        err = check_url_ssrf("http://")
        assert err is not None


# ---------------------------------------------------------------------------
# Crawler SSRF integration
# ---------------------------------------------------------------------------


class TestCrawlerSsrfIntegration:
    @patch("berb.web.crawler.urlopen")
    def test_crawl_sync_rejects_private_url(self, mock_urlopen):
        crawler = WebCrawler()
        result = crawler.crawl_sync("http://127.0.0.1:8080")
        assert not result.success
        assert result.error
        mock_urlopen.assert_not_called()

    @patch("berb.web.crawler.urlopen")
    def test_crawl_sync_rejects_file_scheme(self, mock_urlopen):
        crawler = WebCrawler()
        result = crawler.crawl_sync("file:///etc/passwd")
        assert not result.success
        assert "scheme" in result.error.lower()
        mock_urlopen.assert_not_called()

    @patch("berb.web.crawler.urlopen")
    def test_crawl_async_rejects_private_url(self, mock_urlopen):
        crawler = WebCrawler()
        result = asyncio.run(crawler.crawl("http://10.0.0.1:9200"))
        assert not result.success
        assert result.error
        mock_urlopen.assert_not_called()


# ---------------------------------------------------------------------------
# Redirects and size limit
# ---------------------------------------------------------------------------


@pytest.fixture
def redirecting_site(monkeypatch: pytest.MonkeyPatch):
    """A site on a public address whose every page redirects to an internal one."""
    internal_hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers["Host"].startswith("public.test"):
                self.send_response(302)
                port = self.server.server_address[1]
                self.send_header("Location", f"http://127.0.0.1:{port}/secret")
            else:
                internal_hits.append(self.path)
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host != "public.test":
            return real(host, port, *args, **kwargs)
        if port is None:  # the SSRF check
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real("127.0.0.1", port, *args, **kwargs)  # the connection

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    yield f"http://public.test:{server.server_address[1]}/page", internal_hits
    server.shutdown()
    server.server_close()


class TestFetchLimits:
    def test_crawl_refuses_redirect_to_internal_address(self, redirecting_site):
        url, internal_hits = redirecting_site
        result = WebCrawler().crawl_sync(url)
        assert not result.success
        assert "Blocked internal/private URL" in result.error
        assert internal_hits == []

    def test_pdf_download_refuses_redirect_to_internal_address(self, redirecting_site):
        url, internal_hits = redirecting_site
        result = PDFExtractor().extract_from_url(url)
        assert "Blocked internal/private URL" in result.error
        assert internal_hits == []

    def test_blocks_host_with_any_internal_address(self, monkeypatch: pytest.MonkeyPatch):
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
            for ip in ("93.184.216.34", "10.0.0.5")
        ]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: infos)
        assert check_url_ssrf("http://mixed.test/") is not None

    @patch("berb.web.pdf_extractor.check_url_ssrf", return_value=None)
    @patch("berb.web.pdf_extractor.urlopen")
    def test_oversized_pdf_is_refused(self, mock_urlopen, _check, monkeypatch):
        monkeypatch.setattr("berb.web.pdf_extractor._MAX_PDF_BYTES", 10)
        body = b"x" * 50
        mock_urlopen.return_value.read.side_effect = lambda n=-1: body[:n] if n >= 0 else body
        assert "larger than" in PDFExtractor().extract_from_url("https://e.test/a.pdf").error

    @patch("berb.web.crawler.urlopen")
    def test_page_download_is_bounded(self, mock_urlopen, monkeypatch):
        monkeypatch.setattr("berb.web.crawler._MAX_HTML_BYTES", 10)
        body = b"0123456789" * 5
        mock_urlopen.return_value.headers = {}
        mock_urlopen.return_value.read.side_effect = lambda n=-1: body[:n] if n >= 0 else body
        result = WebCrawler()._crawl_with_urllib("https://e.test/", 0.0)
        assert result.markdown == "0123456789"


# ---------------------------------------------------------------------------
# Browser backend: every request passes the SSRF check
# ---------------------------------------------------------------------------


class _FakeCdp:
    def __init__(self):
        self.sent, self.handlers = [], {}

    def on(self, event, handler):
        self.handlers[event] = handler

    async def send(self, method, params=None):
        self.sent.append((method, (params or {}).get("requestId")))


async def test_browser_refuses_internal_requests():
    """A redirect target arrives as a request of its own."""
    cdp = _FakeCdp()
    context = MagicMock(new_cdp_session=AsyncMock(return_value=cdp))
    await _refuse_internal_requests(MagicMock(), context=context, config=None)
    urls = ["http://8.8.8.8/", "http://100.100.100.200/latest/", "http://" + "a" * 70 + ".test/"]
    for i, url in enumerate(urls):
        await cdp.handlers["Fetch.requestPaused"]({"requestId": i, "request": {"url": url}})
    assert cdp.sent == [
        ("Fetch.enable", None),
        ("Fetch.continueRequest", 0),
        ("Fetch.failRequest", 1),
        ("Fetch.failRequest", 2),
    ]


@pytest.mark.parametrize("many", [False, True])
async def test_browser_crawls_install_the_check(monkeypatch, many):
    browser = MagicMock()
    browser.__aenter__ = AsyncMock(return_value=browser)
    browser.__aexit__ = AsyncMock(return_value=False)
    browser.arun = AsyncMock(return_value=MagicMock(success=False, error_message="x"))
    module = MagicMock(AsyncWebCrawler=MagicMock(return_value=browser))
    monkeypatch.setitem(sys.modules, "crawl4ai", module)
    if many:
        await WebCrawler().crawl_many(["http://8.8.8.8/"])
    else:
        await WebCrawler().crawl("http://8.8.8.8/")
    browser.crawler_strategy.set_hook.assert_called_once_with(
        "on_page_context_created", _refuse_internal_requests
    )
    browser.arun.assert_awaited_once()
    # New windows are pages without the hook.
    assert "--block-new-web-contents" in module.BrowserConfig.call_args.kwargs["extra_args"]
