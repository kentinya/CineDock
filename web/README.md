# Media Inbox 115 管理台

React 19 + TypeScript（strict）+ Vite + Tailwind CSS v4。基础组件来自 shadcn/ui，放在 `src/components/ui/`，只放用到的组件，样式按本项目调整过。

## 开发

```bash
npm ci
npm run dev -- --port 28641   # /api 代理到 http://127.0.0.1:28080（先启动 python -m media_inbox.web）
```

开发服务器的 `/api` 默认代理到本机 28080 端口；要连别的后端（如演示数据实例）时设置 `VITE_API_TARGET`：

```bash
VITE_API_TARGET=http://127.0.0.1:28090 npm run dev
```

## 检查、测试与构建

```bash
npm run typecheck             # 页面代码（tsconfig.app.json）与 vite/vitest 配置（tsconfig.node.json）
npm run lint:eslint
npm test                      # vitest
npm run build                 # 产物在 dist/，由 python -m media_inbox.web 直接托管
```

单元测试放在 `src/__tests__/`，覆盖请求、实时通道、任务操作、配置草稿和状态显示。

首页为转存任务。设置、115 目录和运行日志分别按路由加载。部署在反向代理子路径时，构建前设置 `VITE_BASE_PATH`，例如 `/media-inbox/`。
