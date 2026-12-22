# Media Inbox 115

监听 Telegram 和 RSS，结合 Jellyfin 库存与本程序已核验的转存记录，只将缺失的电影或剧集转存至 115。文件到达、记录写入后即结束。默认不移动、不改名、不分类，也不触发 Jellyfin 扫库。

例如，Jellyfin 有第 1～6 集，本程序已存第 7 集。Telegram 发来第 8 集，RSS 同时推送第 1～8 集合集，程序只转存第 8 集一次。

**文件位置**　沿用 Reelay 的 115 任务目录机制，文件保存在 `指定目录/.reelay-<任务ID>/原文件名`。每次任务使用独立目录，便于请求超时后只读核验。部分客户端可能隐藏点号开头的目录。

## 来源与许可

本项目直接复用 [Derrors/Reelay 1.7.2](https://github.com/Derrors/reelay/tree/7c0e93be315d3e2d109cd31d1680a1d17b168902) 的后端、管理台、网盘客户端和测试，保留原作者 Derrors 的 [MIT 许可及版权声明](LICENSE)。本仓库独立维护，默认关闭原项目更新检查，使用本地源码构建。为减少改动，保留 `reelay` 包名、原有命令和部分界面名称。

新增 RSS/Atom、Jellyfin 只读查重、电影跨分享去重和仅转存模式。实现与限制见[首版说明](docs/plan.md)。已做离线回归，真实账号和网盘写入仍待联调。

## 首次运行

1. 从 [.env.example](.env.example) 复制一份为 `.env`，填写可从容器访问的 Jellyfin 地址和 API Key。可按需填写媒体库 ID 和 RSS 地址。请勿将密钥、私有订阅链接、会话或 `data/` 提交到仓库。
2. 在项目根目录构建并启动管理台。

   ```sh
   docker compose build web
   docker compose up -d --no-build web
   ```

3. 打开 [本机管理台](http://127.0.0.1:28080)，设置密码，配置 Telegram API、TMDB 密钥、115 登录和接收目录。所有来源使用同一个 115 目录。先用独立测试目录验证。
4. 在来源卡片中添加 Telegram 频道或 Bot。添加 RSS 时在同一输入框填写 `rss:film`，订阅地址写在 `.env` 的 `RSS_FILM_URL`。可继续添加 `rss:tv` 和对应的 `RSS_TV_URL`。建卡时确认开启自动处理，规则识别无需 LLM 密钥。
5. 登录 Telegram 个人账号并启动后台。两个容器共用本地构建的镜像和数据卷。

   ```sh
   docker compose run --rm --no-deps -it worker python -m reelay.login
   docker compose up -d --no-build worker
   ```

仅处理自己有权保存的分享。第一次读取 RSS 只记录现有条目，后续每 5 分钟检查更新。Jellyfin 每 10 分钟同步一次。服务不可用或作品无法可靠匹配时，自动放行暂停，已有待确认任务可在管理台重新识别。更改环境变量后重新创建容器。配置示例见 [config.example.yaml](config.example.yaml)。

## 离线验证

使用 Python 3.12、Node.js 22 以上。在已激活的独立虚拟环境运行以下命令。模拟运行使用内存网盘和模拟审批，不访问真实账号。

```sh
python -m pip install -c constraints.txt -e '.[all,dev]'
python -m reelay.main --dry-run
python -m unittest discover -s tests
cd web
npm ci
npm run typecheck
npm run build
npm test
```
