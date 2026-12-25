# CineDock（影坞）

监听 Telegram 和 RSS/Atom，按 Jellyfin 库存与本程序已核验的记录去重。支持 **115 分享转存** 和 **ed2k 离线下载**。文件由 115 接收，核验后即结束，保留文件名和任务目录。程序只读 Jellyfin，不触发扫库。

例如，Jellyfin 有第 1～6 集，本程序已存第 7 集。Telegram 发来第 8 集，RSS 同时推送第 1～8 集合集，程序只转存第 8 集一次。

**文件位置**　文件保存在 `指定目录/.cinedock-<任务ID>/原文件名`。每次任务使用独立目录，便于请求超时后只读核验。部分客户端可能隐藏点号开头的目录。

## 追剧补全

在「设置 → 追剧补全」填写 TMDB 剧集 ID，多个 ID 用逗号分隔。留空则分批检查 Jellyfin 或本程序已核验记录中带 TMDB ID 的剧集，包含已完结剧。建议先保持自动补集关闭，保存设置后点「只查缺集」。预览只读 TMDB 和本地库存。

每点一次「只查缺集」就查下一批，默认每批 20 部。末批只查剩余剧目，再点会从头开始。手动预览进度保存在本机，刷新页面后仍可续查，也可以点「从头查缺集」。手动预览和后台补集分别记录进度。

开启「每天自动补集」并保存后，后台默认每天按服务器本地时间 9 点检查一次。当天超过计划时间且还没检查时会立即执行。也可以点「立即搜索并补集」。每轮默认检查 20 部剧，每部剧在每个 Telegram 来源中最多查 50 条匹配消息，整轮最多新入队 5 条。每条消息可能包含多集。

程序按 TMDB 每集的播出日期核对各正季，跳过特别篇、未播集和日期未知的集。搜索使用已登录的 Telegram 会话，不向频道或 Bot 发消息。消息正文或 ed2k 文件名需要能识别季集，缺少季号时按第一季处理。支持从 Telegraph 文章提取资源链接。RSS 继续接收订阅更新，不参与历史搜索。

候选沿用来源的识别、过滤和审批设置。转存前再次核对剧集身份和目标集，只选择缺少的集。Jellyfin 库存不可用或 115 冷却时暂停补集。检查结果中的入队数只代表提交的消息数，最终转存结果请查看任务列表。

## 来源与许可

本项目直接复用 [Derrors/Reelay 1.7.2](https://github.com/Derrors/reelay/tree/7c0e93be315d3e2d109cd31d1680a1d17b168902) 的后端、管理台、网盘客户端和测试，保留原作者 Derrors 的 [MIT 许可及版权声明](LICENSE)。本仓库独立维护，已移除原项目的更新检查与升级入口，使用本地源码构建。

新增 RSS/Atom、Jellyfin 只读查重和电影跨来源去重。实现与限制见[首版说明](docs/plan.md)。已做离线回归，真实账号和网盘写入仍待联调。

## 从改名前的版本升级

首次安装可跳过本节。新版使用 `cinedock.db`。如果直接连接空卷或未迁移数据库，程序会新建空库，无法根据旧记录去重。

1. 停止 Web 和 Worker，备份完整的 `data/` 或 Docker 数据卷。使用 Compose 时先记下挂载到 `/app/data` 的旧卷实际名称，保留该卷。
2. 对照 [.env.example](.env.example) 更新 Web、代理和数据卷变量的前缀为 `CINEDOCK_`。复用旧卷时在 `.env` 设置 `CINEDOCK_DATA_VOLUME` 为旧卷实际名称，同时设置 `CINEDOCK_EXTERNAL_VOLUME=true`。Jellyfin 连接信息也可迁移到管理台「设置 → Jellyfin」。本地运行可继续使用原数据目录。
3. 在停机状态下将数据目录中原来的任务数据库（上一版为 `media_inbox.db`）改名为 `cinedock.db`。如有同名的 `-wal`、`-shm` 或 `-journal` 文件，保留后缀一起改名。如果新库已存在，请先核对两份数据，避免覆盖。
4. 重新构建并先启动管理台，用原密码重新登录，核对历史任务和 115 目录后再启动 Worker。网盘上的旧任务目录保留原名。

## 首次运行

1. 从 [.env.example](.env.example) 复制一份为 `.env`，按需填写 RSS 地址。Jellyfin 地址与 API Key 可在管理台「设置 → Jellyfin」中填写。请勿将密钥、私有订阅链接、会话或 `data/` 提交到仓库。
2. 在项目根目录构建并启动管理台。

   ```sh
   docker compose build web
   docker compose up -d --no-build web
   ```

3. 打开 [本机管理台](http://127.0.0.1:28080)，设置密码，在「设置 → Jellyfin」填写服务器地址和 API Key，在「设置 → Telegram」填写 Telegram API，配置 TMDB 密钥、115 登录和接收目录。建议先给所有来源指定同一个 115 测试目录。
4. 在来源卡片中添加 Telegram 频道或 Bot。添加 RSS 时在同一输入框填写 `rss:film`，订阅地址写在 `.env` 的 `RSS_FILM_URL`。可继续添加 `rss:tv` 和对应的 `RSS_TV_URL`。默认使用规则识别并自动转存。启用 AI 时，先在「设置 → AI 与 TMDB」填写兼容 OpenAI 的接口、密钥和模型，再在「基础」或已有来源卡片中选择「AI 识别」。
5. 使用 Telegram 时，先登录个人账号。只用 RSS 时跳过登录命令，直接启动后台。两个容器共用本地构建的镜像和数据卷。

   ```sh
   docker compose run --rm --no-deps -it worker python -m cinedock.login
   docker compose up -d --no-build worker
   ```

## 接收规则

- 同一消息同时包含 115 分享和 ed2k 时，优先使用分享。只包含 ed2k 时，程序向 115 提交离线下载，支持单文件和多集合集。需要完整链接和可用的 115 离线下载额度。
- RSS 首次读取只建立基线，之后每 5 分钟检查更新。支持条目正文和链接中的资源，不抓取详情页。Telegram 可从正文、链接和复制按钮读取资源。
- Jellyfin 每 10 分钟同步。库存不可用时不提交新任务。可信 TMDB 匹配缺失、AI 降级或置信度不足时，任务留待人工确认。恢复后可在「转存任务」中重新识别。
- 115 接受请求后若未立即落盘，程序会复查进度并读回文件。已成功的离线下载会清理对应的 115 下载任务记录，网盘文件保留。只有在管理台主动确认「放弃并删除」才会删除未完成任务的目录和其中的文件。
- 修改环境变量后重新创建容器。配置示例见 [config.example.yaml](config.example.yaml)。请只处理自己有权保存的内容。

## 离线验证

使用 Python 3.12、Node.js 22 以上。在已激活的独立虚拟环境运行以下命令。模拟运行使用内存网盘和模拟审批，不访问真实账号。

```sh
python -m pip install -c constraints.txt -e '.[all,dev]'
cinedock --dry-run
python -m unittest discover -s tests
cd web
npm ci
npm run typecheck
npm run build
npm test
```
