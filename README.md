# instagram-daily

Instagram 公开账号视频自动归档 · GitHub Actions 云端挂机 · 无 Cookie · 全免费链路 · WebDAV 存盘 · 飞书战报。

对标本账号下的 [douyin-daily](https://github.com/adgykun/douyin-daily)，把抖音那套「云端定时抓取 → 网盘归档 → 飞书战报 → 增量去重」的骨架，换成 Instagram 的免费引擎链。

> [!IMPORTANT]
> **2026-12-11 实测结论（推翻了原先的「免费链」设想）**
>
> 在 GitHub Actions 机房 IP 与本机双环境实测，以下路线**全部失效**：
>
> | 路线 | 结果 |
> |---|---|
> | IG `web_profile_info` 匿名 API | HTTP 429 |
> | IG `graphql` 查询 | HTTP 401 `require_login` |
> | imginn | HTTP 403（已封） |
> | imgsed / picuki / pixwox | HTTP 403 |
> | dumpor / greatfon | 200 但是空壳 SPA，XHR 无数据 |
> | RSSHub 公共实例 | 403 / 503 |
> | cobalt 公共实例 | 要求 JWT 鉴权 或 Cloudflare 403 |
>
> **只有 Apify 可用**：它用 `x-access-key` 鉴权、不依赖 IP 信誉，
> 且一次调用同时返回 `shortCode` + `videoUrl`，免去单独的取流层。
> 因此本项目默认引擎是 `apify`，`cobalt` / `direct` 仅作为历史保留。
>
> **另实测**：目标账号 `nadiia_fedoriak` 的视频源最高就是 **720×1280**（H.264），
> 不存在 1080 档。想要 1080 只能换博主，工具无法把 720 变成 1080。

## 这个项目能干什么

- 定时（每天一次）自动发现目标博主的新帖子，只抓视频
- 视频文件存到你的 WebDAV 网盘（推荐 InfiniCLOUD，免费 20GB 原生 WebDAV）
- 每次跑完给你发飞书消息，里面带**实测分辨率分布**（这条最关键，能验证到底有没有 1080）
- 增量去重：抓过的记在 `history.json` / `state.json` 并提交回仓库，Runner 每次是干净环境也能续上

## 为什么不用 Cookie

GitHub Actions 的 Runner 是 Azure 机房 IP，IG 对这类 IP 的匿名访问极其严格。所以这套方案**不做登录抓取**，走的是：

| 层 | 免费方案 | 说明 |
|---|---|---|
| 列表发现 | imginn 镜像站 | 匿名可翻主页，抓 shortcode 列表 |
| 取视频流 | cobalt 社区实例 | 指定 `videoQuality: 1080`，源没有就回退次优 |
| 下载 | IG CDN 直链 | 免费，不耗任何 API 额度 |
| 兜底 | yt-dlp 直连 | 免费，机房 IP 大概率失败 |
| 应急 | Apify | 只在上面全挂时手动切，消耗免费额度 |

## 快速开始

### 1. 建仓库

GitHub → New repository → 名字 `instagram-daily` → 选 **Public**（公开仓库 Actions 分钟数不限）→ Create。

把本目录所有文件推上去（`.github/workflows/` 两个工作流必推）。

### 2. 填 Variables 和 Secrets

仓库 → Settings → Secrets and variables → Actions

**Variables（不是 Secret，账号名不敏感）**

| Name | 值 |
|---|---|
| `IG_URL` | 目标账号，如 `nadiia_fedoriak` |

**Secrets**

| Name | 值 |
|---|---|
| `WEBDAV_URL` | `https://aki.teracloud.jp/dav/ig-archive/` |
| `WEBDAV_USER` | InfiniCLOUD 的 Connection ID |
| `WEBDAV_PASS` | InfiniCLOUD 的 **Apps Password**（不是登录密码） |
| `FEISHU_WEBHOOK` | 飞书自定义机器人地址 |
| `COBALT_INSTANCES` | 可选，逗号分隔的免 key 实例 |
| `APIFY_TOKEN` | 可选，应急用 |

### 3. 试跑

Actions → **Instagram 每日归档** → Run workflow → `max` 填 **2** → Run。

跑完看飞书消息里的分辨率：

- 出现 `1080x1920` → 1080 达成，可以全量
- 全是 `720x1280` → 博主的源就是 720，720 就是原画质，别再折腾
- 新增 0、全失败 → 把 Actions 日志里 `列表来源` / `取流失败` 那几行发出来排查

确认没问题后 Run workflow → `max` 填 `400` 做全量，之后每天 cron 自动跑。

## 本地跑（可选）

```bash
pip install -r requirements.txt
python cli.py --env .env --max 2
```

`cli.py` 用干净子进程调 `main.py`，参数可来自命令行或 `.env`。

## 目录结构

```
├─ .github/workflows/
│  ├─ archive.yml      每日归档（cron 北京 06:18）
│  └─ keepalive.yml    每月保活，防 GitHub 停用定时任务
├─ main.py             核心引擎：发现 → 取流 → 下载 → 验分辨率 → 上传 → 战报
├─ ig_core.py          共享层：配置归一化 / 校验 / 飞书推送 / 摘要解析
├─ cli.py              命令行入口
├─ history.json        增量去重（自动提交回仓库）
├─ state.json          seen 列表 + 上次运行时间
├─ requirements.txt    requests + yt-dlp（ffmpeg 由 workflow 装）
└─ .env.example        本地配置示例
```

## 必须知道的几件事

1. **1080 取决于博主上传质量**。博主传的就是 720，任何工具都变不出 1080。所以每轮战报都打分辨率分布，看数据别猜。
2. **免费链不如付费稳**。imginn 可能限流、cobalt 实例会挂会跑路。脚本是多实例顺序 fallback，全挂了再手动 `engine=apify` 用免费额度救场。
3. **别在 Actions 上自建 cobalt**。自建还是机房 IP，照样被 IG 封。要借就借别人跑通、IP 干净的实例。
4. **WebDAV 配额**。InfiniCLOUD 免费 20GB，355 条视频约 2~5GB 装得下。坚果云免费版每月上传只有 1GB，首跑必爆，别用。
5. **media 永不进 git**。仓库里只有 state，视频全在网盘。

## 免责

自用归档工具，仅抓公开账号的公开内容。请遵守目标平台的服务条款与当地法律，不要用于二次分发或商业用途。

## 许可

未指定 License，默认保留所有权利。
