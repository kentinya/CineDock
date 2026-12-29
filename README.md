<p align="center">
  <img src="./web/public/icon-192.png" width="96" height="96" alt="CineDock 图标">
</p>

<h1 align="center">CineDock · 影坞</h1>

<p align="center">
  <strong>从 Telegram 和 RSS 收资源，对照 Jellyfin 查重，只把缺的存进 115。</strong>
</p>

<p align="center">
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-0F766E?style=flat-square"></a>
  <a href="./pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white"></a>
  <a href="./compose.yaml"><img alt="Docker Compose" src="https://img.shields.io/badge/Deploy-Docker_Compose-2496ED?style=flat-square&logo=docker&logoColor=white"></a>
  <a href="https://github.com/kentinya/CineDock/issues"><img alt="GitHub Issues" src="https://img.shields.io/badge/Feedback-GitHub_Issues-24292F?style=flat-square&logo=github&logoColor=white"></a>
</p>

<p align="center">
  <a href="#功能一览">功能</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="./docs/usage.md">使用指南</a> ·
  <a href="#本地开发">本地开发</a> ·
  <a href="#来源与许可">开源许可</a>
</p>

## 功能一览

影坞是一个自托管的媒体转存助手。比如：Jellyfin 已有第 1–6 集，影坞已经转存并核验了第 7 集。这时 Telegram 发来第 8 集，RSS 又推送了第 1–8 集合集，影坞只会转存第 8 集一次。

| 功能 | 能做什么 |
| :--- | :--- |
| **接收与识别** | 监听 Telegram 频道或 Bot、轮询 RSS/Atom。识别 115 分享与 ed2k 链接，也能从 Telegram 消息指向的 Telegraph 文章中提取资源链接。 |
| **电影与剧集去重** | 合并 Jellyfin 库存与已核验的转存记录；过滤已有电影，按季集从合集中选出缺集。Jellyfin 只读，不触发扫库。 |
| **115 转存与核验** | 优先接收 115 分享；仅有 ed2k 时提交 115 离线下载。按片名建立任务目录，保留原文件名。 |
| **历史补录与追剧** | 从可访问的 Telegram 历史消息中预览并勾选补录，或按 TMDB 已播集数检查缺集，定期搜索补全。 |
| **Web 管理台** | 配置来源、保存目录和识别规则，查看任务、处理人工确认和排查日志。规则识别不依赖 AI，也可接入兼容 OpenAI 的服务。 |

```mermaid
flowchart LR
    tg["Telegram"] --> parse["识别 115 分享 / ed2k"]
    rss["RSS / Atom"] --> parse
    parse --> check["查重与选集"]
    jellyfin["Jellyfin（只读）"] --> check
    history["已核验转存记录"] --> check
    check --> drive["115 接收 / 离线下载"]
    drive --> verify["核验文件与记录结果"]
```

## 快速开始

推荐使用 **Docker Compose v2.24 或更新版本**。默认使用 [GitHub Release](https://github.com/kentinya/CineDock/releases) 提供的 Docker 镜像，无需本地编译。Web 管理台和后台 Worker 共用一个镜像和数据卷。

### 1. 启动管理台

```sh
git clone https://github.com/kentinya/CineDock.git
cd CineDock
cp .env.example .env
printf '\nCINEDOCK_IMAGE=ghcr.io/kentinya/cinedock:v0.1.2\n' >> .env
docker pull ghcr.io/kentinya/cinedock:v0.1.2
docker compose up -d --no-build web
```

打开 [http://127.0.0.1:28080](http://127.0.0.1:28080)，首次访问时设置管理密码。Compose 默认只绑定本机，不会把管理台暴露到公网。

### 2. 配置服务和来源

| 入口 | 填写内容 |
| :--- | :--- |
| **设置 → 115 网盘 / 基础** | 登录 115，配置接收目录。首次建议使用单独的测试目录，并选择人工确认。 |
| **设置 → Jellyfin** | 填写服务器地址和 API Key，按需选择要用于查重的媒体库。地址须能从容器内访问；容器里的 `127.0.0.1` 不是宿主机。 |
| **设置 → AI 与 TMDB** | 填写 TMDB 密钥；如选用 AI 识别，再配置兼容 OpenAI 的接口、密钥和模型。 |
| **设置 → 监听来源** | 添加 Telegram 频道或 Bot，或点「添加 RSS 订阅」粘贴 RSS / Atom 地址，点击页面底部的「保存并生效」。RSS 不用改 `.env`。 |
| **设置 → Telegram** | 仅在使用 Telegram 时配置个人账号的 API ID 和 API Hash，保存后执行下方登录命令。 |

如修改了 `.env`，重新创建已启动的容器以加载新配置，例如执行 `docker compose up -d --no-build --force-recreate web`。

### 3. 启动后台

如果使用 Telegram，首次启动后台前先登录个人账号。仅使用 RSS 时跳过登录。

```sh
docker compose run --rm --no-deps worker python -m cinedock.login
```

用步骤 1 已拉取的镜像启动后台，不用重新构建：

```sh
docker compose up -d --no-build worker
docker compose ps
docker compose logs --tail=50 worker
```

RSS 首轮只记录基线，后续更新才会入队。新任务的文件保存在 `指定目录/片名 [cinedock-<任务ID>]/原文件名`。
成功匹配 TMDB 时，目录名会在任务 ID 前加上 `[tmdbid-<TMDB ID>]`。
分享只转存选中的文件，不会为了保留目录名而整包转存；已有的 `.cinedock-<任务ID>` 目录不会自动改名。

> [!IMPORTANT]
> 不要提交 `.env`、私有订阅地址、密钥、Telegram 会话或 `data/`。只处理自己有权保存的内容。真实账号和网盘写入请先用测试目录验证。

## 使用指南

- [更新发布镜像或改用源码构建](docs/usage.md#使用发布镜像)
- [接收规则](docs/usage.md#接收规则)：RSS 轮询、查重条件和 115 核验。
- [追剧补全](docs/usage.md#追剧补全)：先预览缺集，再按需启用定时搜索。
- [从改名前的版本升级](docs/usage.md#从改名前的版本升级)：迁移数据库和数据卷，保留原有去重记录。
- [配置示例](config.example.yaml) · [环境变量模板](.env.example) · [首版设计与边界](docs/plan.md)

## 本地开发

使用 Python 3.12 和 Node.js 24。在独立的 Python 虚拟环境中运行：

```sh
python -m pip install -c constraints.txt -e '.[all,dev]'
cinedock --dry-run
ruff check .
python -m unittest discover -s tests

cd web
npm ci
npm run lint
npm test
npm run build
```

`--dry-run` 使用模拟消息与内存网盘，不访问真实账号。

## 来源与许可

本项目基于 [Derrors/Reelay 1.7.2](https://github.com/Derrors/reelay/tree/7c0e93be315d3e2d109cd31d1680a1d17b168902)，复用其后端、管理台、网盘客户端和测试，并保留原作者 Derrors 的版权声明。影坞独立维护，增加了 RSS/Atom、Jellyfin 只读查重、跨来源电影去重和缺集补全，不使用原项目的更新服务。

源码采用 [MIT License](LICENSE)。发现问题或有改进建议，欢迎提交 [Issue](https://github.com/kentinya/CineDock/issues/new)。
