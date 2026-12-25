# 使用指南

[返回项目首页](../README.md)

## 使用发布镜像

每次发布 [GitHub Release](https://github.com/kentinya/CineDock/releases)，[Docker image 工作流](https://github.com/kentinya/CineDock/actions/workflows/docker-release.yml)都会构建 `linux/amd64` 和 `linux/arm64` 镜像，并推送到 `ghcr.io/kentinya/cinedock`。建议使用 `v1.2.3` 一类的版本标签。正式版同时更新 `latest`；预发布版（例如 `v1.2.3-rc.1`）只推送自己的标签。手动运行工作流可验证构建，不会推送镜像。

首次推送后，仓库维护者需要在 GHCR 的 **Package settings → Change visibility** 将新包设为 **Public**，之后就能匿名拉取。

部署时，在 `.env` 设置 `CINEDOCK_IMAGE=ghcr.io/kentinya/cinedock:v1.2.3`，并把示例版本换成实际 Release 标签。先拉取同一镜像，再用现有 Compose 文件启动服务：

```sh
docker pull ghcr.io/kentinya/cinedock:v1.2.3
docker compose up -d --no-build web
```

按[快速开始](../README.md#快速开始)配置管理台，需要 Telegram 时完成登录，再执行 `docker compose up -d --no-build worker`。升级时先拉取新版、修改 `.env`，然后执行 `docker compose up -d --no-build`；原有数据卷保持不变。使用固定版本标签比跟随 `latest` 更容易回滚。

## 接收规则

- **Telegram**：可从消息正文、链接及复制按钮识别资源，也支持提取 Telegraph 文章里的资源链接。已登录的个人账号可在「设置 → 监听来源」选择「读取历史并转存」，预览后勾选需要补录的消息。
- **RSS/Atom**：首次读取只建立基线，之后每 5 分钟检查更新。支持条目正文与链接，不抓取一般详情页。添加 `rss:tv` 等来源时，在 `.env` 填入对应的 `RSS_TV_URL`。修改环境变量后重新创建相关容器。
- **识别与去重**：可在「基础」或单个来源卡片上选择规则识别或 AI 识别。Jellyfin 每 10 分钟同步，只读访问。库存不可用时不提交新任务；若无法可信匹配 TMDB、AI 降级或置信度不足，任务留待人工确认。恢复后可在「转存任务」重新识别。
- **115 接收**：同一消息同时含 115 分享和 ed2k 时优先使用分享；仅含 ed2k 时由 115 提交离线下载，支持单文件和多集合集，需要完整链接及可用的离线下载额度。
- **落盘核验**：115 接受请求但没有立即落盘时，程序会复查进度并读回文件。成功后清理对应的 115 离线下载任务记录，保留网盘文件。只有在管理台主动确认「放弃并删除」，才会删除未完成任务的目录及文件。

## 追剧补全

1. 打开「设置 → 追剧补全」，填写 TMDB 剧集 ID，多个 ID 用逗号分隔。留空则分批检查 Jellyfin 或转存记录中带 TMDB ID 的剧集，包括已完结剧。
2. 保存后先点**「只查缺集」**。预览只读 TMDB 与库存，不搜索 Telegram，不写入 115。每点一次查下一批，默认每批 20 部；末批结束后回到开头。预览进度会保存，也可点「从头查缺集」重置。
3. 按需开启**「每天自动补集」**并保存。默认每天服务器本地时间 9 点检查，启用时若已过计划时间则执行当天检查。也可点「立即搜索并补集」。默认每轮检查 20 部剧，每部剧在每个 Telegram 来源中最多查 50 条匹配消息，整轮最多新入队 5 条。后台与手动预览的批次进度独立。

程序按 TMDB 播出日期检查正季，跳过特别篇、未播和日期未知的集数。搜索走已登录的 Telegram 会话，不向频道或 Bot 发送消息。消息正文或 ed2k 文件名需能识别季集，缺少季号时按第一季处理。RSS 不参与历史搜索。

候选沿用来源的识别、过滤和审批设置，转存前再次核对剧集身份与目标集。Jellyfin 库存不可用或 115 冷却时暂停。补集报告里的「新入队」是提交的消息数，不代表已存文件数；最终结果请查看任务列表。

## 从改名前的版本升级

影坞使用 `cinedock.db`。若直接接入空卷或未迁移旧数据库，程序会新建空库，无法使用旧记录去重。

1. **停机和备份**：停止 Web 与 Worker，备份完整的 `data/` 或 Docker 数据卷。Compose 用户先记下挂载至 `/app/data` 的旧卷实际名称，不要删除旧卷。
2. **复用数据卷**：对照 [.env.example](../.env.example)，将 Web、代理和数据卷环境变量的前缀更新为 `CINEDOCK_`。复用旧卷时在 `.env` 设置 `CINEDOCK_DATA_VOLUME` 为旧卷实际名称，并设置 `CINEDOCK_EXTERNAL_VOLUME=true`。本地运行可继续使用原数据目录；Jellyfin 连接也可在管理台配置。
3. **迁移任务库**：保持停机，将数据目录里的旧任务数据库（上一版为 `media_inbox.db`）改名为 `cinedock.db`。如有同名的 `-wal`、`-shm` 或 `-journal` 文件，保留后缀一起改名。新库已经存在时，先核对两份数据，不要直接覆盖。
4. **启动和检查**：重新构建并先启动管理台。使用原密码登录，核对历史任务和 115 接收目录后再启动 Worker。网盘中的旧任务目录保留原名。
