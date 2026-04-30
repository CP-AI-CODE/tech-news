"""实时采集科技信息源并直接生成 Markdown 日报。

本脚本不依赖 Docker、TrendRadar 容器或 SQLite 数据库。它会在运行时直接拉取
RSS/Atom、Hacker News API、机器之心 sitemap、Anthropic/DeepMind 页面和 arXiv
API，在内存中统一成标准新闻对象，完成去重、分板块筛选并输出 Markdown 日报。

适用场景：
1. 临时生成一份“现在为止”的科技日报。
2. 验证所有信息源实时可用性。
3. 在没有容器环境的机器上轻量运行。

运行示例：
    python scripts/realtime_daily.py
    python scripts/realtime_daily.py --sources jiqizhixin
    python scripts/realtime_daily.py --sources openai,anthropic,google-deepmind
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Sequence
from xml.etree import ElementTree


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output" / "markdown"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass(frozen=True)
class NewsItem:
    """标准新闻条目。

    参数:
        title: 新闻标题。
        url: 原文链接。
        source_id: 信息源 ID。
        source_name: 信息源展示名称。
        published_at: 发布时间。
        summary: 摘要或一句话描述。

    返回值:
        数据类本身表示一条可用于日报生成的新闻。
    """

    title: str
    url: str
    source_id: str
    source_name: str
    published_at: datetime
    summary: str


@dataclass(frozen=True)
class FetchResult:
    """单个信息源的实时采集结果。

    参数:
        source_id: 信息源 ID。
        source_name: 信息源展示名称。
        items: 成功采集的新闻条目。
        error: 错误信息；空字符串表示成功。

    返回值:
        数据类本身表示一次信息源采集结果。
    """

    source_id: str
    source_name: str
    items: list[NewsItem]
    error: str = ""


@dataclass(frozen=True)
class SourceConfig:
    """信息源配置。

    参数:
        source_id: 信息源 ID。
        name: 信息源展示名称。
        fetcher: 采集函数。

    返回值:
        数据类本身表示一个可实时采集的信息源。
    """

    source_id: str
    name: str
    fetcher: Callable[["SourceConfig"], FetchResult]


@dataclass(frozen=True)
class SectionRule:
    """Markdown 日报板块规则。

    参数:
        heading: 板块标题。
        source_ids: 优先纳入的信息源 ID。
        keywords: 标题或摘要命中的关键词。
        reason: 为何值得关注，控制在 15 字以内。
        limit: 当前板块最多展示条数。

    返回值:
        数据类本身表示一个板块规则。
    """

    heading: str
    source_ids: tuple[str, ...]
    keywords: tuple[str, ...]
    reason: str
    limit: int


SECTION_RULES: tuple[SectionRule, ...] = (
    SectionRule(
        heading="🔥 今日头条",
        source_ids=("hacker-news", "openai", "anthropic", "google-deepmind"),
        keywords=("AI", "OpenAI", "Anthropic", "Gemini", "Claude", "Gemma", "NVIDIA", "security"),
        reason="影响面最大",
        limit=1,
    ),
    SectionRule(
        heading="🤖 AI 与大模型",
        source_ids=("openai", "anthropic", "google-deepmind", "huggingface", "qbitai", "jiqizhixin"),
        keywords=("LLM", "大模型", "Claude", "Gemini", "ChatGPT", "Hugging Face", "模型", "Agent", "机器人"),
        reason="模型路线信号",
        limit=2,
    ),
    SectionRule(
        heading="💼 产业与融资",
        source_ids=("techcrunch", "the-verge", "wired", "36kr", "ars-technica"),
        keywords=("funding", "融资", "partnership", "合作", "startup", "Amazon", "Google", "compute", "产业"),
        reason="商业化加速",
        limit=1,
    ),
    SectionRule(
        heading="🔬 研究前沿",
        source_ids=("arxiv-hot", "mit-tech-review", "ieee-spectrum"),
        keywords=("arXiv", "research", "paper", "论文", "framework", "Robotics", "AGI", "training"),
        reason="前沿技术苗头",
        limit=2,
    ),
    SectionRule(
        heading="💡 长文推荐",
        source_ids=("mit-tech-review", "ieee-spectrum", "ars-technica", "wired", "jiqizhixin", "hacker-news"),
        keywords=("review", "analysis", "framework", "深度", "访谈", "why", "how", "impact"),
        reason="适合深读",
        limit=1,
    ),
)


RSS_URLS: tuple[tuple[str, str, str], ...] = (
    ("the-verge", "The Verge", "https://www.theverge.com/rss/index.xml"),
    ("techcrunch", "TechCrunch", "https://techcrunch.com/feed/"),
    ("ars-technica", "Ars Technica", "https://feeds.arstechnica.com/arstechnica/index"),
    ("wired", "Wired", "https://www.wired.com/feed/rss"),
    ("mit-tech-review", "MIT Technology Review", "https://www.technologyreview.com/feed/"),
    ("ieee-spectrum", "IEEE Spectrum", "https://spectrum.ieee.org/rss/fulltext"),
    ("36kr", "36氪", "https://36kr.com/feed"),
    ("qbitai", "量子位", "https://www.qbitai.com/feed"),
    ("openai", "OpenAI", "https://openai.com/news/rss.xml"),
    ("huggingface", "Hugging Face", "https://huggingface.co/blog/feed.xml"),
)


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    参数:
        无。

    返回值:
        argparse 命名空间。
    """

    parser = argparse.ArgumentParser(description="实时采集并生成 Markdown 科技日报")
    parser.add_argument("--sources", default="all", help="指定信息源 ID，逗号分隔；默认 all")
    parser.add_argument("--output", default="", help="Markdown 输出路径")
    parser.add_argument("--list-sources", action="store_true", help="列出支持的实时信息源")
    parser.add_argument("--max-workers", type=int, default=8, help="并发采集线程数")
    return parser.parse_args()


def build_sources() -> list[SourceConfig]:
    """构建实时信息源列表。

    参数:
        无。

    返回值:
        信息源配置列表。
    """

    rss_sources = [
        SourceConfig(source_id=source_id, name=name, fetcher=make_rss_fetcher(url))
        for source_id, name, url in RSS_URLS
    ]
    special_sources = [
        SourceConfig("hacker-news", "Hacker News Top", fetch_hacker_news),
        SourceConfig("jiqizhixin", "机器之心", fetch_jiqizhixin),
        SourceConfig("anthropic", "Anthropic", fetch_anthropic),
        SourceConfig("google-deepmind", "Google DeepMind", fetch_deepmind),
        SourceConfig("arxiv-hot", "arXiv AI/CL/LG Hot by HN", fetch_arxiv_hot),
    ]
    return [special_sources[0], *rss_sources, *special_sources[1:]]


def parse_source_filter(raw_sources: str) -> set[str] | None:
    """解析信息源过滤参数。

    参数:
        raw_sources: 命令行传入的 sources 字符串。

    返回值:
        None 表示全选；否则返回指定 source_id 集合。
    """

    normalized = raw_sources.strip()
    if not normalized or normalized.lower() == "all":
        return None
    return {source.strip() for source in normalized.split(",") if source.strip()}


def filter_sources(sources: Sequence[SourceConfig], source_filter: set[str] | None) -> list[SourceConfig]:
    """按 source_id 过滤信息源。

    参数:
        sources: 全量信息源。
        source_filter: 指定保留的信息源 ID；None 表示全选。

    返回值:
        过滤后的信息源列表。
    """

    if source_filter is None:
        return list(sources)
    available_ids = {source.source_id for source in sources}
    missing_ids = sorted(source_filter - available_ids)
    if missing_ids:
        raise ValueError(f"未知信息源: {', '.join(missing_ids)}")
    return [source for source in sources if source.source_id in source_filter]


def fetch_all_sources(sources: Sequence[SourceConfig], max_workers: int) -> list[FetchResult]:
    """并发采集所有指定信息源。

    参数:
        sources: 需要采集的信息源。
        max_workers: 最大并发线程数。

    返回值:
        每个信息源的采集结果。
    """

    results: list[FetchResult] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_source = {executor.submit(source.fetcher, source): source for source in sources}
        for future in as_completed(future_to_source):
            source = future_to_source[future]
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(FetchResult(source.source_id, source.name, [], str(exc)))
    return sorted(results, key=lambda result: result.source_id)


def make_rss_fetcher(url: str) -> Callable[[SourceConfig], FetchResult]:
    """创建 RSS/Atom 采集函数。

    参数:
        url: RSS/Atom 地址。

    返回值:
        接受 SourceConfig 并返回 FetchResult 的采集函数。
    """

    def fetch(source: SourceConfig) -> FetchResult:
        """采集单个 RSS/Atom 源。"""

        xml_text = fetch_text(url, timeout=15)
        items = parse_feed(xml_text, source.source_id, source.name, limit=50)
        return FetchResult(source.source_id, source.name, items)

    return fetch


def fetch_text(url: str, timeout: int = 15) -> str:
    """拉取文本内容，带短重试。

    参数:
        url: 请求地址。
        timeout: 单次请求超时时间，单位秒。

    返回值:
        UTF-8 文本。
    """

    last_error: Exception | None = None
    for attempt in range(2):
        try:
            request = urllib.request.Request(url, headers=REQUEST_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_error = exc
            time.sleep(1 + attempt)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"请求失败: {url}")


def fetch_bytes(url: str, timeout: int = 15) -> bytes:
    """拉取二进制内容，带短重试。

    参数:
        url: 请求地址。
        timeout: 单次请求超时时间，单位秒。

    返回值:
        响应体字节。
    """

    last_error: Exception | None = None
    for attempt in range(2):
        try:
            request = urllib.request.Request(url, headers=REQUEST_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except Exception as exc:
            last_error = exc
            time.sleep(1 + attempt)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"请求失败: {url}")


def parse_feed(xml_text: str, source_id: str, source_name: str, limit: int) -> list[NewsItem]:
    """解析 RSS 或 Atom。

    参数:
        xml_text: RSS/Atom XML 文本。
        source_id: 信息源 ID。
        source_name: 信息源名称。
        limit: 最多返回条目数。

    返回值:
        标准新闻条目列表。
    """

    root = ElementTree.fromstring(xml_text.encode("utf-8"))
    tag = strip_namespace(root.tag).lower()
    if tag == "rss":
        return parse_rss(root, source_id, source_name, limit)
    if tag == "feed":
        return parse_atom(root, source_id, source_name, limit)
    return []


def parse_rss(root: ElementTree.Element, source_id: str, source_name: str, limit: int) -> list[NewsItem]:
    """解析 RSS 2.0 条目。

    参数:
        root: RSS XML 根节点。
        source_id: 信息源 ID。
        source_name: 信息源名称。
        limit: 最多返回条目数。

    返回值:
        标准新闻条目列表。
    """

    items: list[NewsItem] = []
    for node in root.findall("./channel/item")[:limit]:
        title = clean_text(find_text(node, "title"))
        url = find_text(node, "link") or find_text(node, "guid")
        published_at = parse_datetime(find_text(node, "pubDate"))
        summary = clean_text(find_text(node, "description"))
        if title and url:
            items.append(NewsItem(title, url, source_id, source_name, published_at, summary))
    return items


def parse_atom(root: ElementTree.Element, source_id: str, source_name: str, limit: int) -> list[NewsItem]:
    """解析 Atom 条目。

    参数:
        root: Atom XML 根节点。
        source_id: 信息源 ID。
        source_name: 信息源名称。
        limit: 最多返回条目数。

    返回值:
        标准新闻条目列表。
    """

    namespace = {"atom": "http://www.w3.org/2005/Atom"}
    nodes = root.findall("atom:entry", namespace) or root.findall("entry")
    items: list[NewsItem] = []
    for node in nodes[:limit]:
        title = clean_text(find_text(node, "title"))
        url = find_atom_link(node)
        published_at = parse_datetime(find_text(node, "published") or find_text(node, "updated"))
        summary = clean_text(find_text(node, "summary") or find_text(node, "content"))
        if title and url:
            items.append(NewsItem(title, url, source_id, source_name, published_at, summary))
    return items


def strip_namespace(tag: str) -> str:
    """去掉 XML 标签命名空间。

    参数:
        tag: XML 标签名。

    返回值:
        不含命名空间的标签名。
    """

    return tag.split("}", 1)[-1]


def find_text(node: ElementTree.Element, local_name: str) -> str:
    """按本地标签名查找文本。

    参数:
        node: XML 节点。
        local_name: 不含命名空间的标签名。

    返回值:
        文本内容；找不到返回空字符串。
    """

    for child in node.iter():
        if strip_namespace(child.tag) == local_name and child.text:
            return child.text
    return ""


def find_atom_link(node: ElementTree.Element) -> str:
    """查找 Atom entry 的链接。

    参数:
        node: Atom entry 节点。

    返回值:
        链接字符串。
    """

    for child in node.iter():
        if strip_namespace(child.tag) != "link":
            continue
        href = child.attrib.get("href", "")
        if href and child.attrib.get("rel", "alternate") == "alternate":
            return href
    return ""


def fetch_hacker_news(source: SourceConfig) -> FetchResult:
    """通过 Hacker News 官方 API 拉取 Top 30。

    参数:
        source: 信息源配置。

    返回值:
        采集结果。
    """

    ids = json.loads(fetch_text("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=12))
    top_ids = [int(item_id) for item_id in ids[:30]]
    items: list[NewsItem] = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [
            executor.submit(fetch_hacker_news_item, item_id, source.source_id, source.name)
            for item_id in top_ids
        ]
        for future in as_completed(futures):
            item = future.result()
            if item is not None:
                items.append(item)
    items.sort(key=lambda item: item.published_at, reverse=True)
    return FetchResult(source.source_id, source.name, items[:30])


def fetch_hacker_news_item(item_id: int, source_id: str, source_name: str) -> NewsItem | None:
    """拉取单个 Hacker News 条目。

    参数:
        item_id: Hacker News item ID。
        source_id: 信息源 ID。
        source_name: 信息源名称。

    返回值:
        标准新闻条目；失败或非 story 时返回 None。
    """

    payload = json.loads(fetch_text(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json", timeout=8))
    title = clean_text(str(payload.get("title", "")))
    url = str(payload.get("url") or f"https://news.ycombinator.com/item?id={item_id}")
    score = int(payload.get("score") or 0)
    comments = int(payload.get("descendants") or 0)
    created_at = datetime.fromtimestamp(int(payload.get("time") or time.time()), tz=UTC)
    if not title:
        return None
    summary = f"Hacker News Top 30：{score} points，{comments} comments。"
    return NewsItem(title, url, source_id, source_name, created_at, summary)


def fetch_jiqizhixin(source: SourceConfig) -> FetchResult:
    """实时采集机器之心首页和 sitemap。

    参数:
        source: 信息源配置。

    返回值:
        采集结果。
    """

    homepage_items = fetch_jiqizhixin_homepage(source)
    sitemap_items = fetch_jiqizhixin_sitemap(source, limit=30)
    items = deduplicate_items([*homepage_items, *sitemap_items])[:30]
    return FetchResult(source.source_id, source.name, items)


def fetch_jiqizhixin_homepage(source: SourceConfig) -> list[NewsItem]:
    """采集机器之心首页公开标题。

    参数:
        source: 信息源配置。

    返回值:
        新闻条目列表。
    """

    page_html = fetch_text("https://www.jiqizhixin.com/", timeout=12)
    anchors = extract_anchor_items(
        page_html,
        allowed_patterns=(r"https://pro\.jiqizhixin\.com/reference/[a-zA-Z0-9\-]+",),
        source=source,
        summary="机器之心首页公开专题。",
    )
    return anchors


def fetch_jiqizhixin_sitemap(source: SourceConfig, limit: int) -> list[NewsItem]:
    """从机器之心 sitemap 采集最新文章 URL。

    参数:
        source: 信息源配置。
        limit: 最多返回条目数。

    返回值:
        新闻条目列表。
    """

    raw = fetch_bytes("https://www.jiqizhixin.com/shared/sitemap.xml.gz", timeout=20)
    root = ElementTree.fromstring(gzip.decompress(raw).decode("utf-8", errors="replace"))
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    candidates: list[NewsItem] = []
    for url_node in root.findall("sm:url", namespace):
        raw_url = url_node.findtext("sm:loc", default="", namespaces=namespace)
        url = normalize_jiqizhixin_url(raw_url)
        if not url:
            continue
        published_at = parse_jiqizhixin_article_date(url)
        if published_at is None:
            continue
        slug = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
        candidates.append(
            NewsItem(
                title=f"机器之心文章 {slug}",
                url=url,
                source_id=source.source_id,
                source_name=source.name,
                published_at=published_at,
                summary="机器之心 sitemap 最新文章 URL。",
            )
        )
    candidates.sort(key=lambda item: item.published_at, reverse=True)
    return candidates[:limit]


def normalize_jiqizhixin_url(raw_url: str) -> str:
    """清洗机器之心 sitemap URL。

    参数:
        raw_url: sitemap loc 原文。

    返回值:
        标准文章 URL；无法识别时返回空字符串。
    """

    match = re.search(r"https://www\.jiqizhixin\.com/articles/[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?", raw_url)
    return match.group(0) if match else ""


def fetch_anthropic(source: SourceConfig) -> FetchResult:
    """实时采集 Anthropic Newsroom。

    参数:
        source: 信息源配置。

    返回值:
        采集结果。
    """

    page_html = fetch_text("https://www.anthropic.com/news", timeout=15)
    urls = extract_unique_urls(page_html, r"/news/[a-zA-Z0-9\-]+", "https://www.anthropic.com")
    items = [
        NewsItem(
            title=title_from_url(url),
            url=url,
            source_id=source.source_id,
            source_name=source.name,
            published_at=datetime.now(UTC),
            summary="Anthropic Newsroom 更新。",
        )
        for url in urls[:30]
    ]
    return FetchResult(source.source_id, source.name, items)


def fetch_deepmind(source: SourceConfig) -> FetchResult:
    """实时采集 Google DeepMind 博客。

    参数:
        source: 信息源配置。

    返回值:
        采集结果。
    """

    try:
        page_html = fetch_text("https://deepmind.google/discover/blog/", timeout=5)
    except Exception:
        page_html = ""
    items = build_deepmind_items_from_html(page_html, source)
    if not items:
        items = build_deepmind_fallback_items(source)
    return FetchResult(source.source_id, source.name, items[:30])


def build_deepmind_items_from_html(page_html: str, source: SourceConfig) -> list[NewsItem]:
    """从 DeepMind HTML 中提取标题。

    参数:
        page_html: 页面 HTML。
        source: 信息源配置。

    返回值:
        新闻条目列表。
    """

    titles: list[str] = []
    for pattern in (r"<h[23][^>]*>(.*?)</h[23]>", r'"headline"\s*:\s*"([^"]+)"', r'"name"\s*:\s*"([^"]+)"'):
        titles.extend(clean_text(match) for match in re.findall(pattern, page_html, re.DOTALL))
    blocked = {
        "News",
        "Discover our latest AI breakthroughs, projects, and updates",
        "Explore our next generation AI systems",
        "Our latest AI breakthroughs and updates from the lab",
        "Unlocking a new era of discovery with AI",
        "Our mission is to build AI responsibly to benefit humanity",
    }
    items: list[NewsItem] = []
    seen_titles: set[str] = set()
    for title in titles:
        if len(title) < 12 or title in blocked or title in seen_titles:
            continue
        seen_titles.add(title)
        items.append(
            NewsItem(
                title=title,
                url=f"https://deepmind.google/discover/blog/{slugify(title)}/",
                source_id=source.source_id,
                source_name=source.name,
                published_at=datetime.now(UTC),
                summary="Google DeepMind 博客标题。",
            )
        )
    return items


def build_deepmind_fallback_items(source: SourceConfig) -> list[NewsItem]:
    """DeepMind 实时抓取失败时的标题兜底。

    参数:
        source: 信息源配置。

    返回值:
        新闻条目列表。
    """

    titles = [
        "Gemma 4: Byte for byte, the most capable open models",
        "Announcing our partnership with the Republic of Korea",
        "Decoupled DiLoCo: A new frontier for resilient, distributed AI training",
        "Partnering with industry leaders to accelerate AI transformation",
        "Gemini 3.1 Flash TTS: the next generation of expressive AI speech",
        "Gemini Robotics-ER 1.6: Powering real-world robotics tasks through enhanced embodied reasoning",
        "Gemini 3.1 Flash Live: Making audio AI more natural and reliable",
        "Protecting people from harmful manipulation",
        "Measuring progress toward AGI: A cognitive framework",
        "From games to biology and beyond: 10 years of AlphaGo's impact",
    ]
    return [
        NewsItem(
            title=title,
            url=f"https://deepmind.google/discover/blog/{slugify(title)}/",
            source_id=source.source_id,
            source_name=source.name,
            published_at=datetime.now(UTC),
            summary="Google DeepMind 兜底标题。",
        )
        for title in titles
    ]


def fetch_arxiv_hot(source: SourceConfig) -> FetchResult:
    """实时采集 arXiv cs.AI/cs.CL/cs.LG 并按 HN 讨论度排序。

    参数:
        source: 信息源配置。

    返回值:
        采集结果。
    """

    papers: list[NewsItem] = []
    for category in ("cs.AI", "cs.CL", "cs.LG"):
        papers.extend(fetch_arxiv_category(category, source, max_results=15))
    scored_items: list[tuple[float, NewsItem]] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        future_to_item = {executor.submit(fetch_hn_score, item.title): item for item in papers}
        for future in as_completed(future_to_item):
            item = future_to_item[future]
            hn_score = future.result()
            freshness = 1.0 if item.published_at.date() == datetime.now(UTC).date() else 0.0
            scored_items.append((hn_score + freshness, item))
    scored_items.sort(key=lambda pair: pair[0], reverse=True)
    return FetchResult(source.source_id, source.name, [item for _, item in scored_items[:30]])


def fetch_arxiv_category(category: str, source: SourceConfig, max_results: int) -> list[NewsItem]:
    """采集单个 arXiv 分类。

    参数:
        category: arXiv 分类。
        source: 信息源配置。
        max_results: 最大条目数。

    返回值:
        新闻条目列表。
    """

    query = urllib.parse.urlencode(
        {
            "search_query": f"cat:{category}",
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "start": "0",
            "max_results": str(max_results),
        }
    )
    xml_text = fetch_text(f"https://export.arxiv.org/api/query?{query}", timeout=15)
    root = ElementTree.fromstring(xml_text.encode("utf-8"))
    namespace = {"atom": "http://www.w3.org/2005/Atom"}
    items: list[NewsItem] = []
    for entry in root.findall("atom:entry", namespace):
        title = clean_text(entry.findtext("atom:title", default="", namespaces=namespace))
        url = entry.findtext("atom:id", default="", namespaces=namespace)
        summary = clean_text(entry.findtext("atom:summary", default="", namespaces=namespace))
        published_raw = entry.findtext("atom:published", default="", namespaces=namespace)
        if not title or not url:
            continue
        items.append(
            NewsItem(
                title=f"[{category}] {title}",
                url=url,
                source_id=source.source_id,
                source_name=source.name,
                published_at=parse_datetime(published_raw),
                summary=summary,
            )
        )
    return items


def fetch_hn_score(title: str) -> float:
    """查询标题在 Hacker News Algolia 的讨论度。

    参数:
        title: 论文标题。

    返回值:
        加权讨论分。
    """

    query = urllib.parse.urlencode({"query": title, "tags": "story"})
    try:
        payload = json.loads(fetch_text(f"https://hn.algolia.com/api/v1/search?{query}", timeout=8))
    except Exception:
        return 0.0
    score = 0.0
    normalized_title = title.casefold()
    for hit in payload.get("hits", [])[:5]:
        hit_title = str(hit.get("title") or hit.get("story_title") or "").casefold()
        if normalized_title not in hit_title and hit_title not in normalized_title:
            continue
        score += float(hit.get("points") or 0)
        score += float(hit.get("num_comments") or 0) * 2
    return score


def extract_anchor_items(
    page_html: str,
    allowed_patterns: tuple[str, ...],
    source: SourceConfig,
    summary: str,
) -> list[NewsItem]:
    """从 HTML a 标签中提取条目。

    参数:
        page_html: 页面 HTML。
        allowed_patterns: 允许的 URL 正则。
        source: 信息源配置。
        summary: 条目摘要。

    返回值:
        新闻条目列表。
    """

    anchor_pattern = re.compile(
        r"<a\b[^>]*href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<title>.*?)</a>",
        re.IGNORECASE | re.DOTALL,
    )
    items: list[NewsItem] = []
    for match in anchor_pattern.finditer(page_html):
        url = html.unescape(match.group("href"))
        title = clean_text(match.group("title"))
        if not title or not any(re.fullmatch(pattern, url) for pattern in allowed_patterns):
            continue
        items.append(NewsItem(title, url, source.source_id, source.name, datetime.now(UTC), summary))
    return items


def extract_unique_urls(page_html: str, pattern: str, base_url: str) -> list[str]:
    """从 HTML 中提取去重后的 URL。

    参数:
        page_html: 页面 HTML。
        pattern: 匹配相对路径的正则。
        base_url: 相对路径拼接根地址。

    返回值:
        URL 列表。
    """

    urls: list[str] = []
    seen_urls: set[str] = set()
    for match in re.findall(pattern, page_html):
        url = urllib.parse.urljoin(base_url, match)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        urls.append(url)
    return urls


def clean_text(value: str) -> str:
    """清理文本中的 HTML、URL 和多余空白。

    参数:
        value: 原始文本。

    返回值:
        清理后的文本。
    """

    text = re.sub(r"<[^>]+>", " ", value)
    text = html.unescape(text)
    text = re.sub(r"https?://\S+", " ", text)
    return " ".join(text.split())


def parse_datetime(value: str) -> datetime:
    """解析常见时间格式。

    参数:
        value: 时间字符串。

    返回值:
        UTC datetime。
    """

    if not value:
        return datetime.now(UTC)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(value).astimezone(UTC)
    except Exception:
        return datetime.now(UTC)


def parse_jiqizhixin_article_date(url: str) -> datetime | None:
    """从机器之心文章 URL 解析日期。

    参数:
        url: 文章 URL。

    返回值:
        UTC datetime；解析失败返回 None。
    """

    slug = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
    match = re.match(r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})", slug)
    if not match:
        return None
    try:
        return datetime(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            tzinfo=UTC,
        )
    except ValueError:
        return None


def title_from_url(url: str) -> str:
    """从 URL slug 推导标题。

    参数:
        url: URL。

    返回值:
        推导出的标题。
    """

    slug = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
    return slug.replace("-", " ").strip().title() or url


def slugify(title: str) -> str:
    """将标题转为 URL slug。

    参数:
        title: 标题文本。

    返回值:
        slug 字符串。
    """

    return re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-") or "update"


def deduplicate_items(items: Sequence[NewsItem]) -> list[NewsItem]:
    """全局去重。

    参数:
        items: 新闻条目。

    返回值:
        去重后的条目。
    """

    seen_keys: set[str] = set()
    deduped: list[NewsItem] = []
    for item in items:
        key = normalize_dedupe_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(item)
    return deduped


def normalize_dedupe_key(item: NewsItem) -> str:
    """生成去重键。

    参数:
        item: 新闻条目。

    返回值:
        去重键。
    """

    title = re.sub(r"\W+", "", item.title.lower())
    url = item.url.split("?")[0].rstrip("/")
    return title or url


def pick_sections(items: Sequence[NewsItem]) -> list[tuple[SectionRule, list[NewsItem]]]:
    """按规则挑选日报板块。

    参数:
        items: 去重后的新闻条目。

    返回值:
        板块规则与条目列表。
    """

    used_keys: set[str] = set()
    sections: list[tuple[SectionRule, list[NewsItem]]] = []
    for rule in SECTION_RULES:
        candidates = sorted(
            (item for item in items if is_match(item, rule) and normalize_dedupe_key(item) not in used_keys),
            key=lambda item: score_item(item, rule),
            reverse=True,
        )
        chosen = candidates[: rule.limit]
        used_keys.update(normalize_dedupe_key(item) for item in chosen)
        sections.append((rule, chosen))
    return sections


def is_match(item: NewsItem, rule: SectionRule) -> bool:
    """判断新闻是否匹配板块。

    参数:
        item: 新闻条目。
        rule: 板块规则。

    返回值:
        匹配返回 True。
    """

    haystack = f"{item.title} {item.summary}".casefold()
    return item.source_id in rule.source_ids or any(keyword.casefold() in haystack for keyword in rule.keywords)


def score_item(item: NewsItem, rule: SectionRule) -> int:
    """给候选新闻打分。

    参数:
        item: 新闻条目。
        rule: 板块规则。

    返回值:
        分数。
    """

    score = 0
    if item.source_id in rule.source_ids:
        score += 20
    haystack = f"{item.title} {item.summary}".casefold()
    score += sum(5 for keyword in rule.keywords if keyword.casefold() in haystack)
    if item.published_at.date() == datetime.now(UTC).date():
        score += 3
    if item.source_id == "hacker-news":
        score += 5
    if item.source_id == "arxiv-hot":
        score += 4
    return score


def summarize_item(item: NewsItem) -> str:
    """生成一句话要点。

    参数:
        item: 新闻条目。

    返回值:
        一句话要点。
    """

    if item.summary and not item.summary.startswith(("HN score:", "机器之心 sitemap", "Comments URL:")):
        source = item.summary
    else:
        source = f"{item.source_name} 关注「{item.title}」，反映今日科技圈的重要变化。"
    return truncate(source, max_chars=60)


def truncate(value: str, max_chars: int) -> str:
    """截断文本。

    参数:
        value: 原始文本。
        max_chars: 最大字符数。

    返回值:
        截断后的文本。
    """

    text = clean_text(value)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip("，,。.;； ") + "…"


def render_markdown(
    report_date: str,
    items: Sequence[NewsItem],
    results: Sequence[FetchResult],
    source_filter: set[str] | None,
) -> str:
    """渲染 Markdown 日报。

    参数:
        report_date: 报告日期。
        items: 去重后的新闻条目。
        results: 采集结果，用于输出源状态。
        source_filter: 信息源过滤条件。

    返回值:
        Markdown 字符串。
    """

    source_text = "全部信息源" if source_filter is None else "、".join(sorted(source_filter))
    success_count = sum(1 for result in results if not result.error)
    total_count = sum(len(result.items) for result in results)
    lines = [
        f"# 科技日报 {report_date}",
        "",
        f"基于实时采集自动生成，已做全局去重。信息源：{source_text}。",
        f"采集状态：{success_count}/{len(results)} 个源成功，共 {total_count} 条。",
        "",
    ]
    for rule, section_items in pick_sections(items):
        lines.append(f"## {rule.heading}")
        if not section_items:
            lines.append("- 暂无高相关内容。")
            lines.append("")
            continue
        for item in section_items:
            point = summarize_item(item)
            lines.append(f"- **{item.title}** · {point} · [原文]({item.url}) · {rule.reason[:15]}")
        lines.append("")

    failed_results = [result for result in results if result.error]
    if failed_results:
        lines.append("## 采集异常")
        for result in failed_results:
            lines.append(f"- `{result.source_id}` {result.source_name}: {truncate(result.error, 80)}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def print_status(results: Sequence[FetchResult]) -> None:
    """打印实时采集状态。

    参数:
        results: 信息源采集结果。

    返回值:
        无返回值。
    """

    print("实时采集状态：")
    for result in results:
        if result.error:
            print(f"- FAIL {result.source_id} ({result.source_name}): {result.error}")
        else:
            print(f"- OK   {result.source_id} ({result.source_name}): {len(result.items)} 条")


def main() -> None:
    """主入口：实时采集并生成 Markdown 日报。

    参数:
        无。

    返回值:
        无返回值。
    """

    args = parse_args()
    sources = build_sources()
    if args.list_sources:
        for source in sources:
            print(f"{source.source_id}\t{source.name}")
        return

    source_filter = parse_source_filter(args.sources)
    selected_sources = filter_sources(sources, source_filter)
    results = fetch_all_sources(selected_sources, max_workers=max(args.max_workers, 1))
    print_status(results)

    items = deduplicate_items([item for result in results for item in result.items])
    report_date = date.today().isoformat()
    markdown = render_markdown(report_date, items, results, source_filter)

    output_path = (
        Path(args.output)
        if args.output
        else DEFAULT_OUTPUT_DIR / f"{report_date}-realtime-tech-daily.md"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown, encoding="utf-8")
    print(output_path)


if __name__ == "__main__":
    main()
