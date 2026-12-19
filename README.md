# 个人版 SOSO 风格 Telegram 搜索机器人

一个**只给你自己用、零广告**的 Telegram 搜索机器人：

- 🕷️ **公开频道滚雪球爬虫**：抓取 `https://t.me/s/<频道名>` 公开网页预览，**无需登录任何 TG 账号**；自动从消息里的 `t.me/xxx` 链接发现新频道，受 `MAX_CHANNELS` 上限约束。
- 🧹 **去广告 & 去重**：内置博彩、跑分/U商、色情引流、emoji 刷屏、空消息等规则（`config/default_ban_rules.txt`），并可在 Bot 里用 `/ban` 动态添加；相同的转发刷屏内容按 SHA-256 指纹只保留第一条。
- 🔍 **Meilisearch 全文检索**：中文友好，毫秒级响应，支持频道权重（`/boost`）让常看的频道排前面。
- 🤖 **SOSO 风格私有 Bot**：白名单只响应 `ALLOWED_USER_IDS`；直接发关键词即搜索；类型筛选（全部/频道/文件/视频/链接）+ 翻页 + 🌐 全网补搜。
- 🌐 **全网补搜**：本地结果少或没有时，用搜索引擎查 `site:t.me 关键词`，并把发现的新频道自动加入本地爬虫队列（越用越全）。
- 👥 **可选 Telethon 群监听**：默认关闭；配置后监听你加入的群的新消息（不做历史全量拉取）。

> 说明：普通群组没有 `t.me/s/` 网页预览，只能记录群资料；要搜群聊消息内容需开启下面的 Telethon 监听。

---

## 三步启动（Docker Compose）

```bash
# 1. 复制配置
cp .env.example .env

# 2. 编辑 .env，填写：
#    BOT_TOKEN=        （找 @BotFather 创建机器人获得）
#    ALLOWED_USER_IDS= （你的数字 user_id，找 @userinfobot 查询；多个用逗号分隔）
#    MEILI_MASTER_KEY= （改成随机长字符串，例如 openssl rand -hex 24）
vim .env

# 3. 启动
docker compose up -d --build
```

然后在 Telegram 里给你的 Bot 发送 `/start`，再直接发关键词即可。

查看日志 / 停止：

```bash
docker compose logs -f crawler      # 看爬虫进度
docker compose logs -f bot
docker compose down                 # 停止（数据保留在 ./data 和 meili_data 卷中）
```

首次启动后，爬虫会自动导入 `config/seeds.txt`（如果存在）或 `config/seeds.example.txt` 里的示例种子频道，然后滚雪球扩展。每个新频道首次抓取最近约 2–3 页（`BACKFILL_PAGES=3`，每页约 20 条），之后每 `CRAWL_INTERVAL_MINUTES` 分钟检查新消息。

## 添加种子频道

两种方式：

1. **在 Bot 里**（推荐，立即优先抓取）：
   ```
   /add @durov
   /add https://t.me/sspai 1.5
   /add @solidot @zaobaosg @github
   ```
2. **改种子文件**：复制 `config/seeds.example.txt` 为 `config/seeds.txt` 并换成你自己的频道（每行一个，后面可加权重），然后 `docker compose restart crawler`。

让某个频道排名更靠前：`/boost @sspai 2.0`（默认 1.0）。

## 调整广告屏蔽

- **Bot 内动态管理**（立即生效于后续抓取）：
  ```
  /ban 关键词
  /ban re:注册.{0,6}送彩金      # 正则
  /unban 关键词
  /bans                        # 查看自定义屏蔽词
  /ban_channel @吵闹的频道     # 屏蔽频道并删除它已索引的内容
  /unban_channel @频道
  ```
- **默认规则文件**：`config/default_ban_rules.txt`，每行一条，`re:` 开头为正则，`#` 开头为注释。修改后 `docker compose restart crawler`。

> 新增屏蔽词只影响之后抓取的消息，已入库的历史消息不会自动删除；如需清理某个频道用 `/ban_channel`。

## Bot 命令一览

| 命令 | 说明 |
| --- | --- |
| `/start` `/help` | 使用说明 |
| `/add <@频道 或 t.me 链接> [权重]` | 添加种子频道并优先抓取，可一次多个 |
| `/boost <@频道> <权重>` | 调整频道权重 |
| `/ban <关键词>` / `/unban <关键词>` / `/bans` | 管理广告屏蔽词 |
| `/ban_channel <@频道>` / `/unban_channel <@频道>` | 屏蔽 / 解除屏蔽频道 |
| `/stats` | 查看频道数、索引文档数、待抓取队列等 |
| `/channels` `[已抓取\|排队中\|已拉黑\|全部]` `[分类]` `[关键词]` | 查看已收录 / 排队中 / 已拉黑频道，支持状态页签、分类筛选（技术/新闻/资源/成人/其他）与翻页 |
| `/tag <@频道> <分类>` | 手动设置频道分类（默认分类或自定义名称；`/tag @频道 auto` 恢复自动分类） |
| `/add <@频道> <分类>` | 添加频道并手动指定分类 |

结果图标：📢 频道 · 📄 文件 · 🎬 视频 · 🖼 图片 · 🔗 链接 · 💬 文字消息。

## 可选：开启 Telethon 群消息监听

1. 打开 <https://my.telegram.org> → API development tools，申请 `api_id` 和 `api_hash`（建议用小号）。
2. 编辑 `.env`：
   ```env
   ENABLE_GROUP_LISTENER=true
   TG_API_ID=123456
   TG_API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   # 可选：只监听指定群，留空表示监听该账号加入的所有群/频道
   LISTEN_CHAT_IDS=
   ```
3. 首次登录（交互式输入手机号和验证码，session 保存在 `./data/listener.session`）：
   ```bash
   docker compose run --rm crawler python -m app.group_listener --login
   ```
4. 重启爬虫容器：`docker compose up -d`。

监听器只处理**新消息**，同样经过去广告和去重；私有群的跳转链接格式为 `https://t.me/c/<内部id>/<消息id>`（需要你本人在该群内才能打开）。

## 关于全网补搜

全网补搜优先请求 DuckDuckGo HTML 版；若服务器 IP 被 DuckDuckGo 的反爬验证拦截，会自动尝试 Bing。两者都拿不到结果时，Bot 会给出 DuckDuckGo / Google 的 `site:t.me` 搜索链接供你手动打开。

## 目录结构

```
.
├── app/
│   ├── bot.py             # 私有搜索 Bot（白名单、SOSO 风格结果、按钮、管理命令）
│   ├── crawler.py         # 公开频道爬虫 + 滚雪球发现（入口：python -m app.crawler）
│   ├── parser.py          # t.me/s/ 页面解析、t.me 链接提取
│   ├── filters.py         # 广告过滤、去重指纹、媒体类型分类
│   ├── db.py              # SQLite（频道队列、去重、屏蔽词、搜索会话）
│   ├── search.py          # Meilisearch 客户端与文档构建
│   ├── web_fallback.py    # 全网补搜（site:t.me）
│   ├── group_listener.py  # 可选 Telethon 群监听
│   └── config.py          # 配置（pydantic-settings）
├── config/
│   ├── seeds.example.txt       # 示例种子频道（可编辑）
│   └── default_ban_rules.txt   # 默认广告屏蔽规则
├── tests/                 # pytest 单元测试
├── docker-compose.yml
├── Dockerfile
├── .env.example
└── requirements.txt / pyproject.toml
```

数据文件：`./data/tgsearch.db`（SQLite）、`./data/listener.session`（Telethon，可选）；Meilisearch 数据在 Docker 卷 `meili_data`。

## 本地开发 / 测试

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

## 注意事项

- 爬虫默认每次请求间隔 3 秒 + 0–2 秒随机抖动，遇到 429/5xx 会指数退避，请勿把间隔调得过小。
- Bot 只响应白名单用户，其他人发消息会被静默忽略。
- 请遵守 Telegram 服务条款，仅索引公开内容并用于个人检索。
