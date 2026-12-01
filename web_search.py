"""
Zero-key real-time web search, category routing (troubleshooting/news/general),
parallel auto-enrichment, and SSRF-hardened webpage text extraction.
"""

from concurrent.futures import ThreadPoolExecutor, wait
import copy
import gzip
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
from typing import Any, Iterable
import urllib.parse
import urllib.request
from urllib.parse import quote, urljoin, urlsplit
import xml.etree.ElementTree as ET

from ddgs import DDGS
from ddgs.engines.bing import Bing

logger = logging.getLogger(__name__)

WEB_SEARCH_OUTER_TIMEOUT_S = 11.0
SEARCH_DEADLINE_S = 9.0
BACKEND_TIMEOUT_S = 4.0
WEBPAGE_OUTER_TIMEOUT_S = 8.0
WEBPAGE_DEADLINE_S = 6.5
WEBPAGE_INNER_TIMEOUT_S = 4.5
AUTO_ENRICH_BUDGET_S = 3.5
AUTO_ENRICH_MAX_URLS = 2
AUTO_ENRICH_EXCERPT_CHARS = 1200

MAX_SEARCH_RESULTS = 5
MAX_SNIPPET_CHARS = 400
MAX_WEBPAGE_BYTES = 524_288
MAX_WEBPAGE_CHARS = 4000
MAX_REDIRECTS = 3

SEARCH_CACHE_TTL_S = 60.0
MAX_CACHE_ENTRIES = 64
USER_AGENT = "SnipTalk/1.0"

ALLOWED_CONTENT_TYPES = frozenset({
    "text/html",
    "text/plain",
    "text/markdown",
    "application/xhtml+xml",
    "application/xml",
    "application/json",
})

_STRONG_TROUBLESHOOT_RE = re.compile(
    r"\b(error|errors|exception|traceback|dll|bsod|crash|crashed|failed|failure|"
    r"install|installing|uninstall|fix|denied|access|timeout|freeze|hanging|not\s+working)\b"
)
_TECH_TROUBLESHOOT_RE = re.compile(
    r"\b(powershell|cmd|wsl|wsl2|driver|drivers|pyqt|pyqt6|pip|npm|docker|port)\b"
)
_NEWS_RE = re.compile(
    r"\b(price|stock|stocks|share|news|today|latest|release|released|outage|down|"
    r"current|update|updates|2026)\b"
)

_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: dict[tuple[str, int, str], tuple[float, dict[str, Any]]] = {}


def normalize_limit(max_results: Any) -> int:
    """Normalizes max_results into [1, MAX_SEARCH_RESULTS]."""
    try:
        limit = int(max_results)
    except (TypeError, ValueError):
        limit = MAX_SEARCH_RESULTS
    return max(1, min(MAX_SEARCH_RESULTS, limit))


def resolve_category(query: str, category: str = "auto") -> str:
    """Resolves explicit or automatic search routing category."""
    cat = str(category or "auto").strip().lower()
    if cat in {"troubleshooting", "news", "general"}:
        return cat
    q = str(query or "").lower()
    if "0x" in q or _STRONG_TROUBLESHOOT_RE.search(q):
        return "troubleshooting"
    if _NEWS_RE.search(q):
        return "news"
    if _TECH_TROUBLESHOOT_RE.search(q):
        return "troubleshooting"
    return "general"


class _HTMLTextExtractor(HTMLParser):
    """
    Extracts readable plain text from HTML while ignoring scripts/boilerplate
    and prioritizing <main>, <article>, or role="main" content when substantial.
    """

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "header", "footer", "aside"})
    _MAIN_TAGS = frozenset({"main", "article"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._tag_stack: list[tuple[str, bool]] = []
        self._main_depth = 0
        self._main_chunks: list[str] = []
        self._body_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS:
            self._skip_depth += 1
        attr_map = {k.lower(): (v or "").lower() for k, v in attrs}
        is_main = lower in self._MAIN_TAGS or attr_map.get("role") == "main"
        self._tag_stack.append((lower, is_main))
        if is_main:
            self._main_depth += 1

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        for idx in range(len(self._tag_stack) - 1, -1, -1):
            t_name, is_main = self._tag_stack[idx]
            if t_name == lower:
                for _, m_flag in self._tag_stack[idx:]:
                    if m_flag and self._main_depth > 0:
                        self._main_depth -= 1
                del self._tag_stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._body_chunks.append(data)
            if self._main_depth > 0:
                self._main_chunks.append(data)

    def get_text(self) -> str:
        main_text = " ".join(" ".join(self._main_chunks).split())
        if len(main_text) >= 150:
            return main_text
        return " ".join(" ".join(self._body_chunks).split())


def _strip_html(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _reject_unsafe_xml(raw_bytes: bytes) -> None:
    """Rejects XML payloads containing DOCTYPE or ENTITY declarations."""
    lower = raw_bytes.lower()
    if b"<!doctype" in lower or b"<!entity" in lower:
        raise ValueError("Unsafe XML DOCTYPE/ENTITY rejected.")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection connecting directly to a pre-validated IP address."""

    def __init__(self, pinned_ip: str, port: int, timeout: float) -> None:
        super().__init__(pinned_ip, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting to a pre-validated IP with SNI verification."""

    def __init__(self, pinned_ip: str, sni_host: str, port: int, timeout: float) -> None:
        super().__init__(pinned_ip, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host
        self._ssl_ctx = ssl.create_default_context()

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._ssl_ctx.wrap_socket(raw_sock, server_hostname=self._sni_host)
        except Exception:
            raw_sock.close()
            raise


def _is_public_ip(raw_addr: str) -> bool:
    """Returns True only if the parsed IP (unwrapping IPv4-mapped IPv6) is globally routable."""
    addr_no_scope = raw_addr.split("%", 1)[0]
    ip = ipaddress.ip_address(addr_no_scope)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def validate_public_url(url: str) -> tuple[str, list[str], int, str]:
    """
    Validates URL scheme, hostname, and resolved public IP addresses to block SSRF.
    Includes a direct IP-literal fast-path before DNS resolution.
    Returns (normalized_host, validated_ips, port, path_and_query).
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string.")

    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {scheme or 'missing'}")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("URL hostname is missing.")

    host = hostname.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or "%" in host:
        raise ValueError(f"Blocked local or invalid hostname: {host}")

    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _is_public_ip(host):
            raise ValueError(f"Blocked non-public IP address for {host}: {host}")
        return host, [host], port, path

    try:
        addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"DNS resolution failed for {host}: {exc}") from exc

    validated_ips: list[str] = []
    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0]
        if not _is_public_ip(ip_str):
            raise ValueError(f"Blocked non-public IP address for {host}: {ip_str}")
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)

    if not validated_ips:
        raise ValueError(f"No valid public IP addresses resolved for {host}")

    return host, validated_ips, port, path


def _read_capped_body(
    response: Any,
    limit_bytes: int,
    deadline: float | None = None,
) -> bytes:
    """Reads up to limit_bytes in bounded chunks while enforcing an optional deadline."""
    chunks: list[bytes] = []
    remaining = limit_bytes
    while remaining > 0:
        if deadline is not None and (deadline - time.monotonic()) <= 0:
            raise TimeoutError("Request timed out.")
        chunk = response.read(min(16384, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def extract_webpage(url: str, timeout_s: float = WEBPAGE_DEADLINE_S) -> dict[str, Any]:
    """
    Fetches an http/https webpage via IP-pinned connections (preventing DNS TOCTOU,
    redirect SSRF, and HTTPS->HTTP downgrades) within a strict monotonic deadline.
    """
    current_url = url.strip() if isinstance(url, str) else ""
    try:
        budget = min(WEBPAGE_DEADLINE_S, max(0.2, float(timeout_s)))
    except (TypeError, ValueError):
        budget = WEBPAGE_DEADLINE_S
    deadline = time.monotonic() + budget
    initial_scheme = urlsplit(current_url).scheme.lower()

    try:
        for _ in range(MAX_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Request timed out.")

            host, validated_ips, port, path = validate_public_url(current_url)
            scheme = urlsplit(current_url).scheme.lower()
            if initial_scheme == "https" and scheme == "http":
                return {
                    "source": "untrusted_webpage",
                    "url": current_url,
                    "error": "Blocked HTTPS to HTTP downgrade redirect",
                }

            default_port = 443 if scheme == "https" else 80
            host_for_header = f"[{host}]" if ":" in host else host
            host_header = host_for_header if port == default_port else f"{host_for_header}:{port}"

            conn: http.client.HTTPConnection
            if scheme == "https":
                conn = _PinnedHTTPSConnection(validated_ips[0], host, port, remaining)
            else:
                conn = _PinnedHTTPConnection(validated_ips[0], port, remaining)

            try:
                conn.request(
                    "GET",
                    path,
                    headers={
                        "Host": host_header,
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html, text/plain, application/json;q=0.8",
                        "Accept-Encoding": "identity",
                        "Connection": "close",
                    },
                )
                rem_after_req = deadline - time.monotonic()
                if rem_after_req <= 0:
                    raise TimeoutError("Request timed out.")
                if getattr(conn, "sock", None) is not None:
                    conn.sock.settimeout(max(0.2, rem_after_req))

                resp = conn.getresponse()

                if 300 <= resp.status < 400:
                    location = resp.getheader("Location")
                    resp.close()
                    if not location:
                        return {
                            "source": "untrusted_webpage",
                            "url": current_url,
                            "error": f"Redirect HTTP {resp.status} missing Location header.",
                        }
                    next_url = urljoin(current_url, location)
                    if scheme == "https" and urlsplit(next_url).scheme.lower() == "http":
                        return {
                            "source": "untrusted_webpage",
                            "url": next_url,
                            "error": "Blocked HTTPS to HTTP downgrade redirect",
                        }
                    current_url = next_url
                    continue

                if not (200 <= resp.status < 300):
                    resp.close()
                    return {
                        "source": "untrusted_webpage",
                        "url": current_url,
                        "error": f"HTTP {resp.status}",
                    }

                raw_ct = resp.getheader("Content-Type")
                if raw_ct is None:
                    media_type = "text/plain"
                else:
                    media_type = raw_ct.split(";", 1)[0].strip().lower()
                if not media_type or media_type not in ALLOWED_CONTENT_TYPES:
                    resp.close()
                    return {
                        "source": "untrusted_webpage",
                        "url": current_url,
                        "error": f"Unsupported Content-Type: {media_type or 'empty'}",
                    }

                rem_body = deadline - time.monotonic()
                if rem_body <= 0:
                    resp.close()
                    raise TimeoutError("Request timed out.")
                if getattr(conn, "sock", None) is not None:
                    conn.sock.settimeout(max(0.2, rem_body))

                body = _read_capped_body(resp, MAX_WEBPAGE_BYTES, deadline=deadline)
                resp.close()
            finally:
                conn.close()

            if media_type in {"text/html", "application/xhtml+xml"}:
                decoded = body.decode("utf-8", errors="replace")
                text = _strip_html(decoded)
            elif media_type == "application/xml":
                _reject_unsafe_xml(body)
                root = ET.fromstring(body.decode("utf-8", errors="replace"))
                text = " ".join(" ".join(root.itertext()).split())
            else:
                decoded = body.decode("utf-8", errors="replace")
                text = " ".join(decoded.split())

            truncated = len(text) > MAX_WEBPAGE_CHARS
            content = text[:MAX_WEBPAGE_CHARS]
            logger.info(
                "read_webpage fetched %d chars (truncated=%s) from %s",
                len(content),
                truncated,
                current_url,
            )
            return {
                "source": "untrusted_webpage",
                "url": current_url,
                "content": content,
                "truncated": truncated,
            }

        return {
            "source": "untrusted_webpage",
            "url": current_url,
            "error": "Too many redirects",
        }
    except Exception as exc:
        logger.warning("extract_webpage failed for %r: %s", current_url or url, exc)
        return {
            "source": "untrusted_webpage",
            "url": current_url or str(url),
            "error": str(exc),
        }


def _http_get_bytes(url: str, headers: dict[str, str], timeout_s: float) -> bytes:
    """Reads capped bytes from an allowlisted https API endpoint via stdlib urlopen."""
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=max(0.3, float(timeout_s))) as resp:
        raw = _read_capped_body(resp, MAX_WEBPAGE_BYTES)
        encoding = ""
        if hasattr(resp, "headers") and resp.headers is not None:
            encoding = str(resp.headers.get("Content-Encoding", "")).lower()
        if "gzip" in encoding:
            return gzip.decompress(raw)
        return raw


def _format_search_results(raw_results: Iterable[Any], limit: int) -> list[dict[str, Any]]:
    """Normalizes dict (DDGS text/news) and object (Bing TextResult) search results."""
    formatted: list[dict[str, Any]] = []
    for item in raw_results:
        if len(formatted) >= limit:
            break
        if isinstance(item, dict):
            title = str(item.get("title", "")).strip()
            url = str(item.get("href") or item.get("url") or "").strip()
            snippet = str(item.get("body") or item.get("snippet") or "").strip()
        else:
            title = str(getattr(item, "title", "")).strip()
            url = str(getattr(item, "href", "") or getattr(item, "url", "")).strip()
            snippet = str(getattr(item, "body", "")).strip()

        if not url or not title:
            continue
        formatted.append({
            "title": title[:200],
            "url": url,
            "snippet": snippet[:MAX_SNIPPET_CHARS],
        })
    return formatted


def _search_bing(query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    try:
        raw = Bing(timeout=max(1, int(timeout_s))).search(query) or []
        return _format_search_results(raw, limit)
    except Exception as exc:
        logger.warning("Search stage bing failed for query %r: %s", query, exc)
        return []


def _search_ddgs_filtered(
    query: str,
    limit: int,
    mode: str,
    timeout_s: float,
) -> list[dict[str, Any]]:
    try:
        client = DDGS(timeout=max(1, int(timeout_s)))
        if mode == "news":
            raw = client.news(query, max_results=limit) or []
        else:
            raw = client.text(query, max_results=limit, backend="yahoo,startpage") or []
        return _format_search_results(raw, limit)
    except Exception as exc:
        logger.warning("Search stage ddgs.%s failed for query %r: %s", mode, query, exc)
        return []


def _search_stackexchange(query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    """Queries StackExchange (superuser + stackoverflow) and batch-fetches accepted answers."""
    se_deadline = time.monotonic() + max(0.5, timeout_s)
    results: list[dict[str, Any]] = []
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }

    for site in ("superuser", "stackoverflow"):
        remaining = se_deadline - time.monotonic()
        if remaining <= 0.2:
            break
        search_url = (
            f"https://api.stackexchange.com/2.3/search/advanced"
            f"?order=desc&sort=relevance&q={quote(query)}&site={site}&pagesize={limit}&filter=withbody"
        )
        try:
            raw = _http_get_bytes(search_url, headers, max(0.3, remaining))
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("StackExchange (%s) search failed for %r: %s", site, query, exc)
            continue

        items = data.get("items") or []
        if not items:
            continue

        answer_ids = [
            str(item["accepted_answer_id"])
            for item in items
            if isinstance(item, dict) and item.get("accepted_answer_id")
        ]
        answers_by_id: dict[int, str] = {}
        if answer_ids:
            rem_ans = se_deadline - time.monotonic()
            if rem_ans > 0.2:
                ans_url = (
                    f"https://api.stackexchange.com/2.3/answers/{';'.join(answer_ids)}"
                    f"?site={site}&filter=withbody"
                )
                try:
                    ans_raw = _http_get_bytes(ans_url, headers, max(0.3, rem_ans))
                    ans_data = json.loads(ans_raw.decode("utf-8", errors="replace"))
                    for ans in ans_data.get("items") or []:
                        if isinstance(ans, dict) and "answer_id" in ans:
                            answers_by_id[int(ans["answer_id"])] = _strip_html(str(ans.get("body", "")))
                except Exception as exc:
                    logger.warning("StackExchange (%s) answer batch failed: %s", site, exc)

        for item in items:
            if not isinstance(item, dict):
                continue
            title = _strip_html(str(item.get("title", ""))).strip()
            link = str(item.get("link", "")).strip()
            if not title or not link:
                continue
            acc_id = item.get("accepted_answer_id")
            q_body = _strip_html(str(item.get("body", "")))
            excerpt = answers_by_id.get(int(acc_id), "") if acc_id else ""
            if not excerpt:
                excerpt = q_body
            results.append({
                "title": f"[{site}] {title}"[:200],
                "url": link,
                "snippet": (excerpt or title)[:MAX_SNIPPET_CHARS],
                "page_excerpt": excerpt[:AUTO_ENRICH_EXCERPT_CHARS],
                "skip_enrich": True,
            })
            if len(results) >= limit:
                return results

    return results[:limit]


def _search_github_issues(query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    """Queries GitHub Issues API (is:issue) without an API key."""
    url = f"https://api.github.com/search/issues?q={quote(query + ' is:issue')}&per_page={limit}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = _http_get_bytes(url, headers, timeout_s)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        formatted: list[dict[str, Any]] = []
        for item in (data.get("items") or [])[:limit]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "")).strip()
            html_url = str(item.get("html_url", "")).strip()
            if not title or not html_url:
                continue
            body_text = " ".join(str(item.get("body") or "").split())
            formatted.append({
                "title": f"[GitHub] {title}"[:200],
                "url": html_url,
                "snippet": (body_text or title)[:MAX_SNIPPET_CHARS],
            })
        return formatted
    except Exception as exc:
        logger.warning("GitHub issues search failed for %r: %s", query, exc)
        return []


def _search_google_news_rss(query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    """Queries Google News RSS without an API key and guards against unsafe XML."""
    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=en-US&gl=US&ceid=US:en"
    headers = {"User-Agent": USER_AGENT}
    try:
        raw = _http_get_bytes(url, headers, timeout_s)
        _reject_unsafe_xml(raw)
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
        formatted: list[dict[str, Any]] = []
        for item in root.findall("./channel/item")[:limit]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link:
                continue
            pub_date = (item.findtext("pubDate") or "").strip()
            desc = _strip_html(item.findtext("description") or "")
            snippet = f"{pub_date} — {desc}".strip(" —") if pub_date else desc
            entry: dict[str, Any] = {
                "title": title[:200],
                "url": link,
                "snippet": (snippet or title)[:MAX_SNIPPET_CHARS],
            }
            if "news.google.com/rss/articles/" in link:
                entry["skip_enrich"] = True
            formatted.append(entry)
        return formatted
    except Exception as exc:
        logger.warning("Google News RSS search failed for %r: %s", query, exc)
        return []


def _run_concurrent_stages(
    stage_fns: dict[str, Any],
    timeout_s: float,
) -> dict[str, list[dict[str, Any]]]:
    """Executes named search callables concurrently within timeout_s without blocking shutdown."""
    outputs: dict[str, list[dict[str, Any]]] = {name: [] for name in stage_fns}
    pool = ThreadPoolExecutor(max_workers=max(1, len(stage_fns)), thread_name_prefix="ws-stage")
    try:
        future_map = {pool.submit(fn): name for name, fn in stage_fns.items()}
        done, not_done = wait(future_map.keys(), timeout=max(0.1, timeout_s))
        for fut in not_done:
            fut.cancel()
        for fut in done:
            name = future_map[fut]
            try:
                outputs[name] = fut.result() or []
            except Exception as exc:
                logger.warning("Concurrent stage %s failed: %s", name, exc)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return outputs


def _merge_dedup(ordered_lists: Iterable[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    seen_urls: set[str] = set()
    merged: list[dict[str, Any]] = []
    for items in ordered_lists:
        for item in items:
            url = str(item.get("url", "")).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


def _auto_enrich_results(results: list[dict[str, Any]], deadline: float) -> int:
    """Fetches up to 2 top URLs concurrently to attach page_excerpt within remaining budget."""
    remaining = deadline - time.monotonic()
    if remaining < 1.2:
        for item in results:
            item.pop("skip_enrich", None)
        return 0

    candidates: list[tuple[int, str]] = []
    for idx, item in enumerate(results):
        if item.get("skip_enrich") or item.get("page_excerpt"):
            continue
        url = str(item.get("url", "")).strip()
        if url.startswith(("http://", "https://")):
            candidates.append((idx, url))
        if len(candidates) >= 4:
            break

    enriched_count = 0
    if candidates:
        budget = min(AUTO_ENRICH_BUDGET_S, remaining)
        pool = ThreadPoolExecutor(max_workers=min(3, len(candidates)), thread_name_prefix="ws-enrich")
        try:
            future_map = {
                pool.submit(extract_webpage, url, budget): idx for idx, url in candidates
            }
            done, not_done = wait(future_map.keys(), timeout=max(0.1, budget))
            for fut in not_done:
                fut.cancel()

            extracted_by_idx: dict[int, str] = {}
            for fut in done:
                idx = future_map[fut]
                try:
                    res = fut.result()
                    content = str(res.get("content", "")).strip() if isinstance(res, dict) else ""
                    if content:
                        extracted_by_idx[idx] = content[:AUTO_ENRICH_EXCERPT_CHARS]
                except Exception:
                    pass

            for idx, _ in candidates:
                if enriched_count >= AUTO_ENRICH_MAX_URLS:
                    break
                if idx in extracted_by_idx:
                    results[idx]["page_excerpt"] = extracted_by_idx[idx]
                    enriched_count += 1
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    for item in results:
        item.pop("skip_enrich", None)
    return enriched_count


def _get_cached_search(cache_key: tuple[str, int, str]) -> dict[str, Any] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _SEARCH_CACHE.get(cache_key)
        if entry is None:
            return None
        ts, payload = entry
        if (now - ts) >= SEARCH_CACHE_TTL_S:
            _SEARCH_CACHE.pop(cache_key, None)
            return None
        result = copy.deepcopy(payload)
        result["cached"] = True
        return result


def _store_cached_search(cache_key: tuple[str, int, str], payload: dict[str, Any]) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        expired = [k for k, (ts, _) in _SEARCH_CACHE.items() if (now - ts) >= SEARCH_CACHE_TTL_S]
        for k in expired:
            _SEARCH_CACHE.pop(k, None)
        while len(_SEARCH_CACHE) >= MAX_CACHE_ENTRIES:
            oldest_key = min(_SEARCH_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _SEARCH_CACHE.pop(oldest_key, None)
        _SEARCH_CACHE[cache_key] = (now, copy.deepcopy(payload))


def search_web(
    query: str,
    max_results: int = MAX_SEARCH_RESULTS,
    category: str = "auto",
) -> dict[str, Any]:
    """
    Executes a category-routed zero-key web search with 60s deepcopy cache,
    strict wall-clock deadline, and parallel auto-enrichment of top URLs.
    """
    if not isinstance(query, str) or not query.strip():
        return {
            "source": "untrusted_web_search",
            "query": "",
            "error": "Search query must be a non-empty string.",
        }

    t0 = time.monotonic()
    deadline = t0 + SEARCH_DEADLINE_S
    clean_query = query.strip()
    limit = normalize_limit(max_results)
    resolved_cat = resolve_category(clean_query, category)
    cache_key = (" ".join(clean_query.lower().split()), limit, resolved_cat)

    cached = _get_cached_search(cache_key)
    if cached is not None:
        logger.info(
            "web_search [cat=%s cached=True] %d results in 0.00s for %r",
            resolved_cat,
            len(cached.get("results", [])),
            clean_query,
        )
        return cached

    results: list[dict[str, Any]] = []
    remaining = deadline - time.monotonic()

    if resolved_cat == "troubleshooting":
        stage_timeout = min(BACKEND_TIMEOUT_S, max(0.5, remaining))
        out = _run_concurrent_stages(
            {
                "stackexchange": lambda: _search_stackexchange(clean_query, limit, stage_timeout),
                "bing": lambda: _search_bing(clean_query, limit, stage_timeout),
                "github": lambda: _search_github_issues(clean_query, limit, stage_timeout),
            },
            timeout_s=stage_timeout,
        )
        results = _merge_dedup((out["stackexchange"], out["bing"], out["github"]), limit)
        if not results and (deadline - time.monotonic()) > 1.2:
            results = _search_ddgs_filtered(
                clean_query, limit, "text", min(BACKEND_TIMEOUT_S, deadline - time.monotonic())
            )
    elif resolved_cat == "news":
        stage_timeout = min(BACKEND_TIMEOUT_S, max(0.5, remaining))
        out = _run_concurrent_stages(
            {
                "bing": lambda: _search_bing(clean_query, limit, stage_timeout),
                "google_news": lambda: _search_google_news_rss(clean_query, limit, stage_timeout),
            },
            timeout_s=stage_timeout,
        )
        results = _merge_dedup((out["bing"], out["google_news"]), limit)
        if not results and (deadline - time.monotonic()) > 1.2:
            results = _search_ddgs_filtered(
                clean_query, limit, "news", min(BACKEND_TIMEOUT_S, deadline - time.monotonic())
            )
        if not results and (deadline - time.monotonic()) > 1.2:
            results = _search_ddgs_filtered(
                clean_query, limit, "text", min(BACKEND_TIMEOUT_S, deadline - time.monotonic())
            )
    else:
        results = _search_bing(clean_query, limit, min(BACKEND_TIMEOUT_S, max(0.5, remaining)))
        if not results and (deadline - time.monotonic()) > 1.2:
            results = _search_ddgs_filtered(
                clean_query, limit, "text", min(BACKEND_TIMEOUT_S, deadline - time.monotonic())
            )
        if not results and (deadline - time.monotonic()) > 1.2:
            results = _search_ddgs_filtered(
                clean_query, limit, "news", min(BACKEND_TIMEOUT_S, deadline - time.monotonic())
            )

    if not results:
        elapsed = time.monotonic() - t0
        logger.warning("web_search [cat=%s] 0 results in %.2fs for %r", resolved_cat, elapsed, clean_query)
        return {
            "source": "untrusted_web_search",
            "query": clean_query,
            "error": "Search failed: No results found.",
        }

    enriched_count = _auto_enrich_results(results, deadline)
    payload: dict[str, Any] = {
        "source": "untrusted_web_search",
        "query": clean_query,
        "category": resolved_cat,
        "results": results,
    }
    _store_cached_search(cache_key, payload)
    logger.info(
        "web_search [cat=%s cached=False] %d results (%d enriched) in %.2fs for %r",
        resolved_cat,
        len(results),
        enriched_count,
        time.monotonic() - t0,
        clean_query,
    )
    return payload
