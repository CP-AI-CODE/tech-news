"""本地 arXiv 热门论文 RSS 服务。

该服务会拉取 arXiv cs.AI、cs.CL、cs.LG 最新论文，再用 Hacker News Algolia
搜索论文标题的讨论情况，按“HN 讨论度 + 新鲜度”排序生成 RSS。TrendRadar 订阅
本服务暴露的 `/arxiv-hot.xml`，即可把“论文热度流”接入每日科技新闻报告。

注意：Twitter/X 没有稳定的免登录公开搜索 API，因此这里不伪造 Twitter 热度。
如果你后续提供 X API 或第三方数据源，可以在 `fetch_discussion_score` 中扩展。
"""

from __future__ import annotations

import html
import gzip
import json
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from xml.etree import ElementTree


ARXIV_API_URL = "https://export.arxiv.org/api/query"
HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
CATEGORIES = ("cs.AI", "cs.CL", "cs.LG")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass(frozen=True)
class ArxivPaper:
    """arXiv 论文条目。

    参数:
        title: 论文标题。
        abstract: 论文摘要。
        url: 论文详情页 URL。
        published_at: 论文发布时间。
        category: arXiv 分类，例如 cs.AI。
        authors: 作者名称列表。

    返回值:
        数据类本身表示一篇可排序、可输出到 RSS 的论文。
    """

    title: str
    abstract: str
    url: str
    published_at: datetime
    category: str
    authors: list[str]


@dataclass(frozen=True)
class DiscussionScore:
    """论文在 Hacker News 上的讨论度。

    参数:
        points: HN 点数总和。
        comments: HN 评论数总和。
        matched_posts: 匹配到的 HN 帖子数。

    返回值:
        数据类本身表示一篇论文的讨论热度。
    """

    points: int
    comments: int
    matched_posts: int

    @property
    def weighted_score(self) -> float:
        """返回用于排序的加权讨论分。"""

        return float(self.points + self.comments * 2 + self.matched_posts * 5)


@dataclass(frozen=True)
class RankedPaper:
    """已经计算热度分的论文。

    参数:
        paper: arXiv 论文。
        discussion: HN 讨论度。
        final_score: 最终排序分数。

    返回值:
        数据类本身表示一条 RSS 输出候选。
    """

    paper: ArxivPaper
    discussion: DiscussionScore
    final_score: float


@dataclass(frozen=True)
class SimpleFeedItem:
    """普通网页源转换后的 RSS 条目。

    参数:
        title: 条目标题。
        url: 条目链接。
        description: 条目描述。
        published_at: 发布时间；网页没有暴露时使用当前时间。

    返回值:
        数据类本身表示一个可写入 RSS 的普通条目。
    """

    title: str
    url: str
    description: str
    published_at: datetime


class ArxivHotFeedCache:
    """带 TTL 的 RSS 缓存，避免每次请求都打 arXiv 和 HN API。"""

    def __init__(self, ttl_seconds: int) -> None:
        """初始化缓存。

        参数:
            ttl_seconds: 缓存有效期，单位秒。

        返回值:
            无返回值。
        """

        self.ttl_seconds = ttl_seconds
        self.updated_at = 0.0
        self.feed_xml = ""

    def get_or_refresh(self) -> str:
        """返回缓存中的 RSS；过期时重新生成。

        参数:
            无。

        返回值:
            RSS XML 字符串。
        """

        now = time.time()
        if self.feed_xml and now - self.updated_at < self.ttl_seconds:
            return self.feed_xml

        ranked_papers = build_ranked_papers()
        self.feed_xml = render_rss(ranked_papers)
        self.updated_at = now
        return self.feed_xml


class GeneratedFeedCache:
    """普通本地转换 RSS 的缓存。

    参数:
        ttl_seconds: 缓存有效期，单位秒。

    返回值:
        数据类本身用于缓存 HTML 转 RSS 的结果。
    """

    def __init__(self, ttl_seconds: int) -> None:
        """初始化缓存。

        参数:
            ttl_seconds: 缓存有效期，单位秒。

        返回值:
            无返回值。
        """

        self.ttl_seconds = ttl_seconds
        self.updated_at = 0.0
        self.feed_xml = ""

    def get_or_refresh(self, builder: Any) -> str:
        """返回缓存中的 RSS；过期时调用 builder 刷新。

        参数:
            builder: 无参数函数，返回 RSS XML 字符串。

        返回值:
            RSS XML 字符串。
        """

        now = time.time()
        if self.feed_xml and now - self.updated_at < self.ttl_seconds:
            return self.feed_xml

        try:
            fresh_feed = builder()
        except Exception:
            if self.feed_xml:
                return self.feed_xml
            raise

        self.feed_xml = fresh_feed
        self.updated_at = now
        return self.feed_xml


def env_int(name: str, default: int) -> int:
    """读取正整数环境变量。

    参数:
        name: 环境变量名称。
        default: 环境变量不存在或非法时使用的默认值。

    返回值:
        解析后的整数。
    """

    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def fetch_text(url: str, timeout: int = 20) -> str:
    """用 urllib 拉取文本内容。

    参数:
        url: 请求地址。
        timeout: 超时时间，单位秒。

    返回值:
        响应文本，按 UTF-8 解码。
    """

    last_error: Exception | None = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=REQUEST_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_error = exc
            time.sleep(1 + attempt * 2)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"请求失败: {url}")


def fetch_bytes(url: str, timeout: int = 20) -> bytes:
    """用 urllib 拉取二进制内容。

    参数:
        url: 请求地址。
        timeout: 超时时间，单位秒。

    返回值:
        响应体原始字节。
    """

    last_error: Exception | None = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=REQUEST_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except Exception as exc:
            last_error = exc
            time.sleep(1 + attempt * 2)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"请求失败: {url}")


def parse_arxiv_datetime(value: str) -> datetime:
    """解析 arXiv Atom 时间字符串。

    参数:
        value: arXiv 返回的 ISO 时间字符串。

    返回值:
        带 UTC 时区的 datetime。
    """

    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def fetch_arxiv_category(category: str, max_results: int) -> list[ArxivPaper]:
    """拉取某个 arXiv 分类的最新论文。

    参数:
        category: arXiv 分类，例如 cs.AI。
        max_results: 最多拉取的论文数量。

    返回值:
        论文列表。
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
    xml_text = fetch_text(f"{ARXIV_API_URL}?{query}")
    root = ElementTree.fromstring(xml_text)
    namespace = {"atom": "http://www.w3.org/2005/Atom"}
    papers: list[ArxivPaper] = []

    for entry in root.findall("atom:entry", namespace):
        title = normalize_space(entry.findtext("atom:title", default="", namespaces=namespace))
        abstract = normalize_space(entry.findtext("atom:summary", default="", namespaces=namespace))
        url = entry.findtext("atom:id", default="", namespaces=namespace)
        published_raw = entry.findtext("atom:published", default="", namespaces=namespace)
        authors = [
            normalize_space(author.findtext("atom:name", default="", namespaces=namespace))
            for author in entry.findall("atom:author", namespace)
        ]
        if not title or not url or not published_raw:
            continue
        papers.append(
            ArxivPaper(
                title=title,
                abstract=abstract,
                url=url,
                published_at=parse_arxiv_datetime(published_raw),
                category=category,
                authors=[author for author in authors if author],
            )
        )

    return papers


def normalize_space(value: str) -> str:
    """压缩字符串中的连续空白。

    参数:
        value: 待处理字符串。

    返回值:
        空白归一化后的字符串。
    """

    return " ".join(value.split())


def fetch_discussion_score(title: str) -> DiscussionScore:
    """查询论文标题在 Hacker News 上的讨论度。

    参数:
        title: 论文标题。

    返回值:
        HN 讨论度评分。
    """

    query = urllib.parse.urlencode({"query": title, "tags": "story"})
    try:
        payload = json.loads(fetch_text(f"{HN_SEARCH_URL}?{query}", timeout=12))
    except Exception:
        return DiscussionScore(points=0, comments=0, matched_posts=0)

    hits = payload.get("hits", [])
    points = 0
    comments = 0
    matched_posts = 0
    normalized_title = title.casefold()

    for hit in hits[:5]:
        if not isinstance(hit, dict):
            continue
        hn_title = str(hit.get("title") or hit.get("story_title") or "")
        if not hn_title:
            continue
        # Algolia 可能返回宽泛结果；用标题互含降低误匹配。
        hn_title_normalized = hn_title.casefold()
        if normalized_title not in hn_title_normalized and hn_title_normalized not in normalized_title:
            continue
        points += int(hit.get("points") or 0)
        comments += int(hit.get("num_comments") or 0)
        matched_posts += 1

    return DiscussionScore(points=points, comments=comments, matched_posts=matched_posts)


def build_ranked_papers() -> list[RankedPaper]:
    """构建按热度排序的论文列表。

    参数:
        无。

    返回值:
        已排序的论文列表。
    """

    max_papers_per_category = env_int("MAX_PAPERS_PER_CATEGORY", 60)
    max_items = env_int("MAX_ITEMS", 30)
    papers: list[ArxivPaper] = []

    for category in CATEGORIES:
        try:
            papers.extend(fetch_arxiv_category(category, max_papers_per_category))
        except Exception:
            continue

    unique_papers = deduplicate_papers(papers)
    ranked: list[RankedPaper] = []

    with ThreadPoolExecutor(max_workers=8) as executor:
        future_to_paper = {
            executor.submit(fetch_discussion_score, paper.title): paper for paper in unique_papers
        }
        for future in as_completed(future_to_paper):
            paper = future_to_paper[future]
            discussion = future.result()
            age_hours = max((datetime.now(UTC) - paper.published_at).total_seconds() / 3600, 1)
            freshness_score = max(48 - age_hours, 0) / 48
            final_score = discussion.weighted_score + freshness_score
            ranked.append(RankedPaper(paper=paper, discussion=discussion, final_score=final_score))

    ranked.sort(key=lambda item: item.final_score, reverse=True)
    return ranked[:max_items]


def deduplicate_papers(papers: list[ArxivPaper]) -> list[ArxivPaper]:
    """按 arXiv URL 去重论文。

    参数:
        papers: 原始论文列表。

    返回值:
        去重后的论文列表。
    """

    seen_urls: set[str] = set()
    unique_papers: list[ArxivPaper] = []
    for paper in papers:
        if paper.url in seen_urls:
            continue
        seen_urls.add(paper.url)
        unique_papers.append(paper)
    return unique_papers


def render_rss(items: list[RankedPaper]) -> str:
    """将排序后的论文渲染为 RSS XML。

    参数:
        items: 排序后的论文列表。

    返回值:
        RSS XML 字符串。
    """

    now = datetime.now(UTC)
    item_xml = "\n".join(render_rss_item(item) for item in items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>arXiv AI/CL/LG Hot by HN</title>
    <link>https://arxiv.org/</link>
    <description>arXiv cs.AI/cs.CL/cs.LG papers ranked by Hacker News discussion signals.</description>
    <language>en-us</language>
    <lastBuildDate>{format_datetime(now)}</lastBuildDate>
{item_xml}
  </channel>
</rss>
"""


def render_rss_item(item: RankedPaper) -> str:
    """渲染单个 RSS item。

    参数:
        item: 已排序论文条目。

    返回值:
        RSS item XML 字符串。
    """

    paper = item.paper
    authors = ", ".join(paper.authors[:6])
    title = f"[{paper.category}] {paper.title}"
    description = (
        f"HN score: {item.discussion.weighted_score:.0f}; "
        f"points: {item.discussion.points}; comments: {item.discussion.comments}; "
        f"matched posts: {item.discussion.matched_posts}. "
        f"Authors: {authors}. Abstract: {paper.abstract}"
    )
    return f"""    <item>
      <title>{html.escape(title)}</title>
      <link>{html.escape(paper.url)}</link>
      <guid>{html.escape(paper.url)}</guid>
      <pubDate>{format_datetime(paper.published_at)}</pubDate>
      <description>{html.escape(description)}</description>
    </item>"""


def build_anthropic_feed() -> str:
    """从 Anthropic Newsroom 页面生成 RSS。

    参数:
        无。

    返回值:
        RSS XML 字符串。
    """

    page_html = fetch_text("https://www.anthropic.com/news", timeout=25)
    urls = extract_unique_urls(page_html, r"/news/[a-zA-Z0-9\-]+", "https://www.anthropic.com")
    items = [
        SimpleFeedItem(
            title=title_from_url(url),
            url=url,
            description="Anthropic Newsroom update.",
            published_at=datetime.now(UTC),
        )
        for url in urls[:30]
    ]
    return render_simple_rss(
        title="Anthropic News",
        link="https://www.anthropic.com/news",
        description="Anthropic newsroom updates converted to RSS locally.",
        items=items,
    )


def build_deepmind_feed() -> str:
    """从 Google DeepMind Blog 页面生成 RSS。

    参数:
        无。

    返回值:
        RSS XML 字符串。
    """

    blog_url = "https://deepmind.google/discover/blog/"
    try:
        page_html = fetch_text(blog_url, timeout=5)
    except Exception:
        page_html = ""

    items = build_deepmind_items_from_html(page_html)
    if not items:
        items = build_deepmind_fallback_items()

    return render_simple_rss(
        title="Google DeepMind Blog",
        link=blog_url,
        description="Google DeepMind blog updates converted to RSS locally with retry and fallback.",
        items=items,
    )


def build_deepmind_items_from_html(page_html: str) -> list[SimpleFeedItem]:
    """从 DeepMind 博客 HTML 中提取条目。

    参数:
        page_html: DeepMind 博客页面 HTML。

    返回值:
        DeepMind 条目列表。
    """

    if not page_html:
        return []

    anchor_items = extract_anchor_items(
        page_html,
        allowed_url_patterns=[
            r"https://deepmind\.google/discover/blog/[a-zA-Z0-9\-/]+",
            r"/discover/blog/[a-zA-Z0-9\-/]+",
        ],
    )
    if anchor_items:
        return normalize_deepmind_items(anchor_items)

    # DeepMind 页面有时首屏只暴露标题文本，链接由前端脚本补齐。
    title_candidates = []
    for pattern in [
        r"<h[23][^>]*>(.*?)</h[23]>",
        r'"headline"\s*:\s*"([^"]+)"',
        r'"name"\s*:\s*"([^"]+)"',
    ]:
        title_candidates.extend(clean_html_text(match) for match in re.findall(pattern, page_html, re.DOTALL))

    items: list[SimpleFeedItem] = []
    seen_titles: set[str] = set()
    for title in title_candidates:
        if not is_deepmind_news_title(title) or title in seen_titles:
            continue
        seen_titles.add(title)
        items.append(
            SimpleFeedItem(
                title=title,
                url=f"https://deepmind.google/discover/blog/{slugify_title(title)}/",
                description="Google DeepMind blog title extracted from the public page.",
                published_at=datetime.now(UTC),
            )
        )
        if len(items) >= 30:
            break
    return items


def build_deepmind_fallback_items() -> list[SimpleFeedItem]:
    """返回 DeepMind 抓取失败时的静态兜底条目。

    参数:
        无。

    返回值:
        内置标题列表转换出的 RSS 条目。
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
        SimpleFeedItem(
            title=title,
            url=f"https://deepmind.google/discover/blog/{slugify_title(title)}/",
            description="Google DeepMind fallback item generated because live fetch was unavailable.",
            published_at=datetime.now(UTC),
        )
        for title in titles
    ]


def normalize_deepmind_items(items: list[SimpleFeedItem]) -> list[SimpleFeedItem]:
    """规范化 DeepMind 链接条目。

    参数:
        items: 从 HTML a 标签解析出的条目。

    返回值:
        URL 绝对化、去重后的条目。
    """

    normalized_items: list[SimpleFeedItem] = []
    seen_urls: set[str] = set()
    for item in items:
        url = urllib.parse.urljoin("https://deepmind.google", item.url)
        if url in seen_urls or not is_deepmind_news_title(item.title):
            continue
        seen_urls.add(url)
        normalized_items.append(
            SimpleFeedItem(
                title=item.title,
                url=url,
                description="Google DeepMind blog update.",
                published_at=datetime.now(UTC),
            )
        )
        if len(normalized_items) >= 30:
            break
    return normalized_items


def is_deepmind_news_title(title: str) -> bool:
    """判断文本是否像 DeepMind 新闻标题。

    参数:
        title: 候选标题。

    返回值:
        是新闻标题则返回 True。
    """

    if len(title) < 12 or len(title) > 180:
        return False
    blocked = {
        "News",
        "Discover our latest AI breakthroughs, projects, and updates",
        "Explore our next generation AI systems",
        "Our latest AI breakthroughs and updates from the lab",
        "Unlocking a new era of discovery with AI",
        "Our mission is to build AI responsibly to benefit humanity",
    }
    return title not in blocked


def slugify_title(title: str) -> str:
    """将标题转换为 URL slug。

    参数:
        title: 标题文本。

    返回值:
        小写、短横线连接的 slug。
    """

    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")
    return slug or "deepmind-update"


def build_jiqizhixin_feed() -> str:
    """从机器之心 sitemap 和公开网页生成 RSS。

    参数:
        无。

    返回值:
        RSS XML 字符串。sitemap 可提供文章 URL 和更新时间；公开首页可补充少量真实标题。
    """

    homepage_items = build_jiqizhixin_homepage_items()
    sitemap_items = build_jiqizhixin_sitemap_items(limit=30)
    items: list[SimpleFeedItem] = []
    seen_urls: set[str] = set()

    # 首页条目有真实标题，优先展示；sitemap 条目数量更完整，用作补充。
    for item in [*homepage_items, *sitemap_items]:
        if item.url in seen_urls:
            continue
        seen_urls.add(item.url)
        items.append(item)

    return render_simple_rss(
        title="机器之心",
        link="https://www.jiqizhixin.com/",
        description="机器之心本地转换 RSS：优先使用首页标题，补充 sitemap 最新文章 URL。",
        items=items[:30],
    )


def build_jiqizhixin_homepage_items() -> list[SimpleFeedItem]:
    """从机器之心公开首页提取带标题的条目。

    参数:
        无。

    返回值:
        首页中公开暴露的条目列表。
    """

    source_urls = [
        "https://www.jiqizhixin.com/",
        "https://www.jiqizhixin.com/articles",
        "https://www.jiqizhixin.com/categories/basic",
    ]
    items: list[SimpleFeedItem] = []
    seen_urls: set[str] = set()

    for source_url in source_urls:
        try:
            page_html = fetch_text(source_url, timeout=12)
        except Exception:
            continue
        candidates = extract_anchor_items(
            page_html,
            allowed_url_patterns=[
                r"https://www\.jiqizhixin\.com/articles/[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+",
                r"https://pro\.jiqizhixin\.com/reference/[a-zA-Z0-9\-]+",
            ],
        )
        for item in candidates:
            if item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            items.append(item)

    return items


def build_jiqizhixin_sitemap_items(limit: int) -> list[SimpleFeedItem]:
    """从机器之心 sitemap 提取最新文章 URL。

    参数:
        limit: 最多返回的条目数量。

    返回值:
        按 lastmod 倒序排列的 sitemap 条目。
    """

    sitemap_url = "https://www.jiqizhixin.com/shared/sitemap.xml.gz"
    try:
        sitemap_xml = gzip.decompress(fetch_bytes(sitemap_url, timeout=30)).decode(
            "utf-8",
            errors="replace",
        )
    except Exception:
        return []

    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    root = ElementTree.fromstring(sitemap_xml)
    entries: list[tuple[datetime, datetime, str]] = []

    for url_node in root.findall("sm:url", namespace):
        raw_url = url_node.findtext("sm:loc", default="", namespaces=namespace)
        url = normalize_jiqizhixin_article_url(raw_url)
        if not url:
            continue
        lastmod_raw = url_node.findtext("sm:lastmod", default="", namespaces=namespace)
        lastmod_at = parse_optional_datetime(lastmod_raw)
        article_date = parse_jiqizhixin_article_date(url)
        if article_date is None:
            continue
        entries.append((article_date, lastmod_at, url))

    entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [
        SimpleFeedItem(
            title=f"机器之心文章 {article_slug(url)}",
            url=url,
            description=(
                "机器之心 sitemap 文章 URL。站点当前对未登录/非浏览器请求返回数据服务页，"
                "因此 sitemap 只能稳定提供 URL 和更新时间，不能稳定提供标题正文。"
            ),
            published_at=article_date,
        )
        for article_date, _, url in entries[:limit]
    ]


def normalize_jiqizhixin_article_url(raw_url: str) -> str:
    """清洗机器之心 sitemap 中异常拼接的文章 URL。

    参数:
        raw_url: sitemap 中的原始 loc 内容。

    返回值:
        标准文章 URL；不匹配文章路径时返回空字符串。
    """

    match = re.search(r"https://www\.jiqizhixin\.com/articles/[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[0-9]+)?", raw_url)
    return match.group(0) if match else ""


def parse_optional_datetime(value: str) -> datetime:
    """解析可选 ISO 时间。

    参数:
        value: ISO 时间字符串。

    返回值:
        解析成功则返回对应时间，否则返回当前 UTC 时间。
    """

    if not value:
        return datetime.now(UTC)
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return datetime.now(UTC)


def article_slug(url: str) -> str:
    """提取机器之心文章 slug。

    参数:
        url: 文章 URL。

    返回值:
        URL 最后一段 slug。
    """

    return urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]


def parse_jiqizhixin_article_date(url: str) -> datetime | None:
    """从机器之心文章 URL 中解析发布日期。

    参数:
        url: 文章 URL，例如 https://www.jiqizhixin.com/articles/2026-04-28-13。

    返回值:
        解析出的 UTC 日期；解析失败时返回 None。
    """

    slug = article_slug(url)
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


def extract_anchor_items(page_html: str, allowed_url_patterns: list[str]) -> list[SimpleFeedItem]:
    """从 HTML 的 a 标签中提取 RSS 条目。

    参数:
        page_html: 页面 HTML。
        allowed_url_patterns: 允许保留的绝对 URL 正则列表。

    返回值:
        从链接文本和 href 中提取出的条目列表。
    """

    items: list[SimpleFeedItem] = []
    anchor_pattern = re.compile(
        r"<a\b[^>]*href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<title>.*?)</a>",
        re.IGNORECASE | re.DOTALL,
    )
    for match in anchor_pattern.finditer(page_html):
        url = html.unescape(match.group("href"))
        title = clean_html_text(match.group("title"))
        if not title:
            continue
        if not any(re.fullmatch(pattern, url) for pattern in allowed_url_patterns):
            continue
        items.append(
            SimpleFeedItem(
                title=title,
                url=url,
                description="机器之心公开网页条目。本地转换器从公开 HTML 提取。",
                published_at=datetime.now(UTC),
            )
        )
    return items


def clean_html_text(value: str) -> str:
    """清理 HTML 片段中的标签和实体。

    参数:
        value: HTML 文本片段。

    返回值:
        纯文本内容。
    """

    without_tags = re.sub(r"<[^>]+>", "", value)
    return normalize_space(html.unescape(without_tags))


def extract_unique_urls(page_html: str, pattern: str, base_url: str) -> list[str]:
    """从 HTML 中提取去重后的 URL。

    参数:
        page_html: 页面 HTML。
        pattern: 匹配相对路径的正则。
        base_url: 相对路径要拼接的站点根地址。

    返回值:
        去重后的绝对 URL 列表。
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


def title_from_url(url: str) -> str:
    """根据 URL slug 生成可读标题。

    参数:
        url: 文章 URL。

    返回值:
        从 slug 派生出的标题。
    """

    slug = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
    return slug.replace("-", " ").strip().title() or url


def render_simple_rss(title: str, link: str, description: str, items: list[SimpleFeedItem]) -> str:
    """渲染普通 RSS XML。

    参数:
        title: 频道标题。
        link: 频道链接。
        description: 频道描述。
        items: RSS 条目列表。

    返回值:
        RSS XML 字符串。
    """

    now = datetime.now(UTC)
    item_xml = "\n".join(render_simple_rss_item(item) for item in items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>{html.escape(title)}</title>
    <link>{html.escape(link)}</link>
    <description>{html.escape(description)}</description>
    <language>en-us</language>
    <lastBuildDate>{format_datetime(now)}</lastBuildDate>
{item_xml}
  </channel>
</rss>
"""


def render_simple_rss_item(item: SimpleFeedItem) -> str:
    """渲染普通 RSS item。

    参数:
        item: 普通 RSS 条目。

    返回值:
        RSS item XML 字符串。
    """

    return f"""    <item>
      <title>{html.escape(item.title)}</title>
      <link>{html.escape(item.url)}</link>
      <guid>{html.escape(item.url)}</guid>
      <pubDate>{format_datetime(item.published_at)}</pubDate>
      <description>{html.escape(item.description)}</description>
    </item>"""


class FeedRequestHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理器。"""

    def do_GET(self) -> None:
        """处理 GET 请求。

        参数:
            无。

        返回值:
            无返回值，直接写 HTTP 响应。
        """

        parsed_path = urllib.parse.urlparse(self.path).path
        if parsed_path not in {
            "/",
            "/arxiv-hot.xml",
            "/anthropic.xml",
            "/deepmind.xml",
            "/jiqizhixin.xml",
        }:
            self.send_error(404, "Not Found")
            return

        try:
            if parsed_path == "/anthropic.xml":
                feed_xml = ANTHROPIC_CACHE.get_or_refresh(build_anthropic_feed)
            elif parsed_path == "/deepmind.xml":
                feed_xml = DEEPMIND_CACHE.get_or_refresh(build_deepmind_feed)
            elif parsed_path == "/jiqizhixin.xml":
                feed_xml = JIQIZHIXIN_CACHE.get_or_refresh(build_jiqizhixin_feed)
            else:
                feed_xml = CACHE.get_or_refresh()
        except Exception as exc:
            self.send_error(502, f"Failed to build feed: {exc}")
            return

        body = feed_xml.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """减少默认访问日志噪音。

        参数:
            format: 日志格式字符串。
            args: 格式化参数。

        返回值:
            无返回值。
        """

        return


CACHE = ArxivHotFeedCache(ttl_seconds=env_int("CACHE_TTL_SECONDS", 21600))
ANTHROPIC_CACHE = GeneratedFeedCache(ttl_seconds=env_int("CACHE_TTL_SECONDS", 21600))
DEEPMIND_CACHE = GeneratedFeedCache(ttl_seconds=env_int("CACHE_TTL_SECONDS", 21600))
JIQIZHIXIN_CACHE = GeneratedFeedCache(ttl_seconds=env_int("CACHE_TTL_SECONDS", 21600))


def main() -> None:
    """启动 HTTP 服务。

    参数:
        无。

    返回值:
        无返回值。
    """

    port = env_int("PORT", 8765)
    server = ThreadingHTTPServer(("0.0.0.0", port), FeedRequestHandler)
    print(f"arxiv-hot-rss listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
