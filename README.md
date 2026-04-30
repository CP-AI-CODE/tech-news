# Tech News Radar

面向 AI 与科技从业者的新闻采集和日报生成工具。项目基于 [TrendRadar](https://github.com/sansan0/TrendRadar) 做了定制化改造，聚焦高信噪比科技信息源，并补充了实时采集、Markdown 日报、本地 RSS 适配和 arXiv 热门论文排序。

你可以用它做两件事：

- 长期运行：每天定时采集科技新闻，生成 TrendRadar HTML 报告。
- 即时运行：不启动 Docker、不依赖 SQLite，直接实时抓取信息源并生成 Markdown 科技日报。

## 核心特性

- 精选信息源：Hacker News、The Verge、TechCrunch、Ars Technica、Wired、MIT Technology Review、IEEE Spectrum、36氪、量子位、机器之心、OpenAI、Anthropic、Google DeepMind、Hugging Face。
- 本地 RSS 适配：为机器之心、Anthropic、Google DeepMind 等非标准 RSS 来源提供本地转换和兜底。
- arXiv 热门论文：实时拉取 `cs.AI`、`cs.CL`、`cs.LG`，结合 Hacker News 讨论度和新鲜度排序。
- Markdown 科技日报：输出五个板块，适合直接阅读、转发或二次加工。
- 指定信息源：可以只看机器之心，也可以只看 OpenAI、Anthropic、DeepMind 等源。
- 双运行模式：既支持 Docker/DB 长期运行，也支持纯 Python 实时采集。

## 相比原 TrendRadar 的改造

原始 TrendRadar 是通用热点和舆情聚合工具。本项目在它的基础上做了面向科技新闻的定向增强：

- 关闭泛娱乐热榜，默认聚焦 AI、开发者、科技产业和研究前沿。
- 重配 RSS 源，加入英文科技媒体、中文 AI 媒体和官方 AI 博客。
- 新增 `arxiv-hot-rss` 本地服务，补齐 arXiv 热门论文、机器之心 sitemap、Anthropic 页面和 DeepMind 页面转换。
- 新增 `scripts/generate_daily_markdown.py`，从 TrendRadar SQLite 数据库生成结构化 Markdown 日报。
- 新增 `scripts/realtime_daily.py`，支持不依赖容器和数据库的实时采集日报。
- 增加按信息源过滤能力，支持 `--sources jiqizhixin` 这类精确日报生成。

## 信息源

默认覆盖以下类别：

- 技术圈风向：Hacker News Top 30
- 消费科技与产业：The Verge、TechCrunch、Ars Technica、Wired
- 深度技术解读：MIT Technology Review、IEEE Spectrum
- 中文视角：36氪、量子位、机器之心
- 官方博客：OpenAI、Anthropic、Google DeepMind、Hugging Face
- 研究前沿：arXiv `cs.AI`、`cs.CL`、`cs.LG`

## 快速开始：实时模式

如果只是想现在生成一份科技日报，推荐先用实时模式。它不需要 Docker，也不需要数据库。

```bash
python scripts/realtime_daily.py
```

输出位置：

```text
output/markdown/YYYY-MM-DD-realtime-tech-daily.md
```

查看支持的信息源：

```bash
python scripts/realtime_daily.py --list-sources
```

只看机器之心：

```bash
python scripts/realtime_daily.py --sources jiqizhixin
```

只看几个 AI 官方源：

```bash
python scripts/realtime_daily.py --sources openai,anthropic,google-deepmind,huggingface
```

实时采集会打印每个源的状态，例如：

```text
OK   hacker-news (Hacker News Top): 30 条
OK   jiqizhixin (机器之心): 30 条
OK   arxiv-hot (arXiv AI/CL/LG Hot by HN): 30 条
```

## 长期运行：Docker 模式

如果希望每天自动采集、保留 SQLite 数据和 HTML 报告，可以使用 Docker Compose。

```bash
cp docker/.env.example docker/.env
docker compose --env-file docker/.env -f docker/docker-compose.yml up -d --build
```

本地报告：

```text
http://localhost:8080
```

arXiv 热门论文 RSS：

```text
http://localhost:8765/arxiv-hot.xml
```

查看日志：

```bash
docker compose --env-file docker/.env -f docker/docker-compose.yml logs -f
```

停止服务：

```bash
docker compose --env-file docker/.env -f docker/docker-compose.yml down
```

## Markdown 日报

日报包含五个固定板块：

- 🔥 今日头条
- 🤖 AI 与大模型
- 💼 产业与融资
- 🔬 研究前沿
- 💡 长文推荐

每条新闻格式：

```text
标题 · 一句话要点 · 原文链接 · 为何值得关注
```

如果已经使用 Docker/DB 模式完成采集，可以从当天 SQLite 数据库生成 Markdown：

```bash
python scripts/generate_daily_markdown.py --date 2026-04-29
```

输出位置：

```text
output/markdown/2026-04-29-tech-daily.md
```

指定信息源：

```bash
python scripts/generate_daily_markdown.py --date 2026-04-29 --sources jiqizhixin
python scripts/generate_daily_markdown.py --date 2026-04-29 --sources jiqizhixin,openai,anthropic
```

查看当天数据库中可用的信息源：

```bash
python scripts/generate_daily_markdown.py --date 2026-04-29 --list-sources
```

## 配置推送

Docker 模式复用 TrendRadar 的推送能力。编辑 `docker/.env` 即可配置 ntfy、Telegram、飞书、企业微信、邮件等渠道。

ntfy 示例：

```env
NTFY_TOPIC=your-private-topic-name
```

也可以填写：

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
FEISHU_WEBHOOK_URL=
WEWORK_WEBHOOK_URL=
EMAIL_FROM=
EMAIL_PASSWORD=
EMAIL_TO=
```

`docker/.env` 已被 `.gitignore` 忽略，不要提交真实 token、webhook 或邮箱授权码。

## 启用 AI 筛选或分析

默认使用关键词筛选，不需要 AI API Key。

如果要用 AI 筛选，把 `config/config.yaml` 改成：

```yaml
filter:
  method: "ai"
```

然后在 `docker/.env` 中配置：

```env
AI_API_KEY=your_api_key
AI_MODEL=deepseek/deepseek-chat
```

AI 兴趣描述在：

```text
config/ai_interests.txt
```

如果要启用 AI 分析：

```yaml
ai_analysis:
  enabled: true
```

并设置：

```env
AI_ANALYSIS_ENABLED=true
AI_API_KEY=your_api_key
```

## 调整运行频率

编辑 `docker/.env`：

```env
# 每天 08:00 和 20:00
CRON_SCHEDULE=0 8,20 * * *

# 每 30 分钟
CRON_SCHEDULE=*/30 * * * *
```

## 目录结构

```text
config/                    TrendRadar 配置、关键词、AI 兴趣描述
docker/                    Docker Compose 和环境变量模板
scripts/generate_daily_markdown.py
                           从 SQLite 生成 Markdown 日报
scripts/realtime_daily.py  实时采集并生成 Markdown 日报
services/arxiv-hot-rss/    本地 RSS 适配服务
```

## 注意

- Twitter/X 没有稳定的免登录公开搜索 API，因此 arXiv 热度目前只结合 Hacker News 讨论信号。
- 机器之心文章页对普通请求不总是返回完整正文，因此当前主要通过 sitemap 获取最新 URL，通过首页获取部分真实标题。
- `output/`、`docker/.env`、`.vscode/` 已被忽略，避免上传本地数据和敏感配置。
