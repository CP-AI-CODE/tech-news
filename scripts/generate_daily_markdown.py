"""根据 TrendRadar 当天采集的 RSS SQLite 数据生成结构化 Markdown 科技日报。

脚本从 `output/rss/YYYY-MM-DD.db` 读取已落库的新闻，按标题和链接全局去重，
再按五个固定板块进行优先级筛选，输出满足“标题 · 一句话要点 · 原文链接 ·
为何值得关注”的 Markdown 日报。实现不依赖大模型，适合放入本机定时任务中
稳定运行；如果未来要升级为 LLM 摘要，可以复用本脚本的数据抽取和去重层。
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from html import unescape
from pathlib import Path
from typing import Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output" / "markdown"


@dataclass(frozen=True)
class NewsItem:
    """单条新闻记录。

    参数:
        title: 新闻标题。
        url: 原文链接。
        feed_id: RSS 源 ID。
        feed_name: RSS 源展示名称。
        published_at: 发布时间字符串。
        summary: RSS 摘要或描述。

    返回值:
        数据类本身表示一条可用于日报筛选的新闻。
    """

    title: str
    url: str
    feed_id: str
    feed_name: str
    published_at: str
    summary: str


@dataclass(frozen=True)
class SectionRule:
    """日报板块筛选规则。

    参数:
        heading: Markdown 板块标题。
        feed_ids: 优先纳入的 RSS 源 ID。
        keywords: 标题或摘要命中时纳入的关键词。
        reason: “为何值得关注”字段，长度不超过 15 个字。
        limit: 当前板块最多展示条数。

    返回值:
        数据类本身表示一个板块的筛选策略。
    """

    heading: str
    feed_ids: tuple[str, ...]
    keywords: tuple[str, ...]
    reason: str
    limit: int


SECTION_RULES: tuple[SectionRule, ...] = (
    SectionRule(
        heading="🔥 今日头条",
        feed_ids=("hacker-news", "openai", "anthropic", "google-deepmind"),
        keywords=("AI", "OpenAI", "Anthropic", "Gemini", "Claude", "Gemma", "NVIDIA", "security"),
        reason="影响面最大",
        limit=1,
    ),
    SectionRule(
        heading="🤖 AI 与大模型",
        feed_ids=("openai", "anthropic", "google-deepmind", "huggingface", "qbitai", "jiqizhixin"),
        keywords=("LLM", "大模型", "Claude", "Gemini", "ChatGPT", "Hugging Face", "模型", "Agent", "机器人"),
        reason="模型路线信号",
        limit=2,
    ),
    SectionRule(
        heading="💼 产业与融资",
        feed_ids=("techcrunch", "the-verge", "wired", "36kr", "ars-technica"),
        keywords=("funding", "融资", "partnership", "合作", "startup", "Amazon", "Google", "compute", "产业"),
        reason="商业化加速",
        limit=1,
    ),
    SectionRule(
        heading="🔬 研究前沿",
        feed_ids=("arxiv-hot", "mit-tech-review", "ieee-spectrum"),
        keywords=("arXiv", "research", "paper", "论文", "framework", "Robotics", "AGI", "training"),
        reason="前沿技术苗头",
        limit=2,
    ),
    SectionRule(
        heading="💡 长文推荐",
        feed_ids=("mit-tech-review", "ieee-spectrum", "ars-technica", "wired", "jiqizhixin", "hacker-news"),
        keywords=("review", "analysis", "framework", "深度", "访谈", "why", "how", "impact"),
        reason="适合深读",
        limit=1,
    ),
)


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    参数:
        无。

    返回值:
        argparse 命名空间，包含日期和输出路径。
    """

    parser = argparse.ArgumentParser(description="生成 Markdown 科技日报")
    parser.add_argument("--date", default=date.today().isoformat(), help="日报日期，格式 YYYY-MM-DD")
    parser.add_argument("--db", default="", help="RSS SQLite 数据库路径，默认 output/rss/YYYY-MM-DD.db")
    parser.add_argument("--output", default="", help="Markdown 输出路径")
    parser.add_argument(
        "--sources",
        default="all",
        help="指定信息源 feed_id，逗号分隔；默认 all，例如 jiqizhixin 或 jiqizhixin,openai",
    )
    parser.add_argument("--list-sources", action="store_true", help="列出当天数据库中可用的信息源")
    return parser.parse_args()


def load_sources(db_path: Path) -> list[tuple[str, str, int]]:
    """读取当天数据库中的可用信息源。

    参数:
        db_path: TrendRadar RSS 数据库路径。

    返回值:
        元组列表，依次为 feed_id、展示名称、条目数量。
    """

    if not db_path.exists():
        raise FileNotFoundError(f"RSS 数据库不存在: {db_path}")

    query = """
        SELECT
            f.id,
            f.name,
            COUNT(i.id) AS item_count
        FROM rss_feeds f
        LEFT JOIN rss_items i ON i.feed_id = f.id
        GROUP BY f.id, f.name
        ORDER BY f.id
    """
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(query).fetchall()
    return [(str(feed_id), str(name), int(count)) for feed_id, name, count in rows]


def load_news_items(db_path: Path) -> list[NewsItem]:
    """从 RSS SQLite 数据库读取新闻。

    参数:
        db_path: TrendRadar RSS 数据库路径。

    返回值:
        新闻列表，按发布时间倒序。
    """

    if not db_path.exists():
        raise FileNotFoundError(f"RSS 数据库不存在: {db_path}")

    query = """
        SELECT
            i.title,
            i.url,
            i.feed_id,
            COALESCE(f.name, i.feed_id) AS feed_name,
            COALESCE(i.published_at, i.first_crawl_time) AS published_at,
            COALESCE(i.summary, '') AS summary
        FROM rss_items i
        LEFT JOIN rss_feeds f ON i.feed_id = f.id
        ORDER BY datetime(COALESCE(i.published_at, i.first_crawl_time)) DESC
    """
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(query).fetchall()

    return [
        NewsItem(
            title=clean_text(str(row[0])),
            url=str(row[1]),
            feed_id=str(row[2]),
            feed_name=str(row[3]),
            published_at=str(row[4]),
            summary=clean_text(str(row[5])),
        )
        for row in rows
        if row[0] and row[1]
    ]


def parse_source_filter(raw_sources: str) -> set[str] | None:
    """解析信息源过滤参数。

    参数:
        raw_sources: 命令行传入的 sources 字符串。

    返回值:
        None 表示不过滤；否则返回需要保留的 feed_id 集合。
    """

    normalized = raw_sources.strip()
    if not normalized or normalized.lower() == "all":
        return None
    return {source.strip() for source in normalized.split(",") if source.strip()}


def filter_items_by_sources(items: Sequence[NewsItem], source_filter: set[str] | None) -> list[NewsItem]:
    """按 feed_id 过滤新闻。

    参数:
        items: 新闻列表。
        source_filter: 允许保留的 feed_id；None 表示不过滤。

    返回值:
        过滤后的新闻列表。
    """

    if source_filter is None:
        return list(items)
    return [item for item in items if item.feed_id in source_filter]


def clean_text(value: str) -> str:
    """清理 HTML、实体和多余空白。

    参数:
        value: 原始文本。

    返回值:
        清理后的纯文本。
    """

    text = re.sub(r"<[^>]+>", " ", value)
    text = unescape(text)
    text = re.sub(r"https?://\S+", " ", text)
    return " ".join(text.split())


def deduplicate_items(items: Sequence[NewsItem]) -> list[NewsItem]:
    """按规范化标题和 URL 全局去重。

    参数:
        items: 原始新闻列表。

    返回值:
        去重后的新闻列表。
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
        用于全局去重的字符串。
    """

    title = re.sub(r"\W+", "", item.title.lower())
    url = item.url.split("?")[0].rstrip("/")
    return title or url


def pick_sections(items: Sequence[NewsItem]) -> dict[str, list[NewsItem]]:
    """按固定板块挑选新闻。

    参数:
        items: 已去重新闻列表。

    返回值:
        板块标题到新闻条目的映射。
    """

    used_keys: set[str] = set()
    sections: dict[str, list[NewsItem]] = {}
    for rule in SECTION_RULES:
        candidates = sorted(
            (item for item in items if is_match(item, rule) and normalize_dedupe_key(item) not in used_keys),
            key=lambda item: score_item(item, rule),
            reverse=True,
        )
        chosen = candidates[: rule.limit]
        sections[rule.heading] = chosen
        used_keys.update(normalize_dedupe_key(item) for item in chosen)
    return sections


def is_match(item: NewsItem, rule: SectionRule) -> bool:
    """判断新闻是否匹配板块。

    参数:
        item: 新闻条目。
        rule: 板块规则。

    返回值:
        匹配则返回 True。
    """

    haystack = f"{item.title} {item.summary}".casefold()
    return item.feed_id in rule.feed_ids or any(keyword.casefold() in haystack for keyword in rule.keywords)


def score_item(item: NewsItem, rule: SectionRule) -> int:
    """给候选新闻打分。

    参数:
        item: 新闻条目。
        rule: 板块规则。

    返回值:
        分数越高越优先展示。
    """

    score = 0
    if item.feed_id in rule.feed_ids:
        score += 20
    haystack = f"{item.title} {item.summary}".casefold()
    score += sum(5 for keyword in rule.keywords if keyword.casefold() in haystack)
    score += freshness_bonus(item.published_at)
    if item.feed_id == "hacker-news":
        score += 5
    if item.feed_id == "arxiv-hot":
        score += 4
    return score


def freshness_bonus(published_at: str) -> int:
    """根据发布时间给新内容加分。

    参数:
        published_at: 发布时间字符串。

    返回值:
        新鲜度分数。
    """

    try:
        parsed = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return 0
    today = datetime.now(parsed.tzinfo).date() if parsed.tzinfo else date.today()
    return 3 if parsed.date() == today else 0


def summarize_item(item: NewsItem) -> str:
    """生成一句话要点。

    参数:
        item: 新闻条目。

    返回值:
        60 字以内的一句话要点。
    """

    if item.summary and not item.summary.startswith(("HN score:", "机器之心 sitemap", "Comments URL:")):
        source = item.summary
    else:
        source = infer_point_from_title(item.title, item.feed_name)
    return truncate_sentence(source, max_chars=60)


def infer_point_from_title(title: str, feed_name: str) -> str:
    """根据标题和来源生成兜底要点。

    参数:
        title: 新闻标题。
        feed_name: 来源名称。

    返回值:
        一句话要点。
    """

    return f"{feed_name} 关注「{title}」，反映今日科技圈的重要变化。"


def truncate_sentence(value: str, max_chars: int) -> str:
    """截断一句话，保留完整感。

    参数:
        value: 原始句子。
        max_chars: 最大字符数。

    返回值:
        截断后的句子。
    """

    text = clean_text(value)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip("，,。.;； ") + "…"


def reason_for(item: NewsItem, heading: str) -> str:
    """生成“为何值得关注”字段。

    参数:
        item: 新闻条目。
        heading: 板块标题。

    返回值:
        不超过 15 个字的关注理由。
    """

    for rule in SECTION_RULES:
        if rule.heading == heading:
            return rule.reason[:15]
    return "值得跟踪"


def render_markdown(
    report_date: str,
    sections: dict[str, list[NewsItem]],
    source_filter: set[str] | None,
) -> str:
    """渲染 Markdown 日报。

    参数:
        report_date: 日报日期。
        sections: 板块到新闻条目的映射。
        source_filter: 当前日报使用的信息源过滤条件。

    返回值:
        Markdown 字符串。
    """

    source_text = "全部信息源" if source_filter is None else "、".join(sorted(source_filter))
    lines = [
        f"# 科技日报 {report_date}",
        "",
        f"基于今日本地采集源自动生成，已做全局去重。信息源：{source_text}。",
        "",
    ]
    for heading, items in sections.items():
        lines.append(f"## {heading}")
        if not items:
            lines.append("- 暂无高相关内容。")
            lines.append("")
            continue
        for item in items:
            point = summarize_item(item)
            reason = reason_for(item, heading)
            lines.append(f"- **{item.title}** · {point} · [原文]({item.url}) · {reason}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def main() -> None:
    """生成 Markdown 日报。

    参数:
        无。

    返回值:
        无返回值；写入 Markdown 文件并打印输出路径。
    """

    args = parse_args()
    report_date = args.date
    db_path = Path(args.db) if args.db else PROJECT_ROOT / "output" / "rss" / f"{report_date}.db"
    if args.list_sources:
        for feed_id, name, count in load_sources(db_path):
            print(f"{feed_id}\t{name}\t{count}")
        return

    output_path = (
        Path(args.output)
        if args.output
        else DEFAULT_OUTPUT_DIR / f"{report_date}-tech-daily.md"
    )

    source_filter = parse_source_filter(args.sources)
    items = filter_items_by_sources(load_news_items(db_path), source_filter)
    if source_filter is not None and not items:
        available = ", ".join(feed_id for feed_id, _, _ in load_sources(db_path))
        raise ValueError(f"指定信息源没有数据: {sorted(source_filter)}。可用信息源: {available}")

    items = deduplicate_items(items)
    sections = pick_sections(items)
    markdown = render_markdown(report_date, sections, source_filter)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown, encoding="utf-8")
    print(output_path)


if __name__ == "__main__":
    main()
