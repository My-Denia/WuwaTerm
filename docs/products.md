# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `d3eeb2a5` | [v1.0.0](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.0) | 生产 API 已部署，沿用 0.42.0／0.43.0 的 4.0.0 双库（`TERMS_BUILDER_VERSION = 3`，`kb_builder_version = 6`，`KB_CONTENT_VERSION = 2`），原生内核 wheel 保持 `0.4.6`，新增自托管自定义模型参数自适应与安全故障细节、一步更新游戏数据脚本与名字边界重测，安装器默认网页为 `web-v1.0.0`、独立包内置网页 1.0.0。回退点为 0.43.0，沿用同一份 4.0.0 双库；只退 Core 不必动网页。 |
| Web | `e1a12e05` | [web-v1.0.0](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.0.0) | GitHub 发布包已更新至 1.0.0；公共站于 2026-12-26 11:42:41（北京时间）切换至 Sites 版本 61（网页 1.0.0，来源 `e1a12e05`，Web CI `51870195163` 的 `public-build-dist`，已应用 D1 迁移 `0002`、`0003`，绑定、环境变量名、权限、域名与 v8 稿件格式不变），回退点为 Sites 版本 60（网页 0.26.0，直接重新部署，数据库不用动，可直接搭配 Core 0.41.0／0.42.0／0.43.0／1.0.0 运行；不可退回版本 58／网页 0.24.0）。自托管升级 1.0.0 前请先把 Core 升到 0.43.0 或更高版本（搭配 Core 1.0.0 或更高版本才能显示模型失败的具体原因）；翻译稿件最低需要 Core 0.39.0；v8 稿件需要 Windows 0.27.0 或更高版本才能直接打开，0.26.0 及更早版本需先用「另存兼容副本」。 |
| Windows | `6055d993` | [v0.29.0](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.29.0) | 未签名便携包内置 Core 0.42.0 和本地 Web 0.26.0。支持 `.wuwaterm` v1–v8；远程模式连接与查词要求 Core 0.32.0 或更高版本，翻译要求 Core 0.39.0 或更高版本。在 Windows 0.29.0 或网页 0.26.0 及更高版本保存、且还有未回答缺段提问的 v8 稿件，互通前请先把两端升到这两个版本或更高版本；用网页 0.25.0 或 Windows 0.27.0／0.28.0 打开可能配错段。 |
| Telegram | `dbb55677` | [v0.20.2](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.20.2) | 生产机器人通过 HTTP 连接 Core。长帖和带格式的帖需要 Core 0.39.0 或更高版本。回退到 0.20.1 时保留配置和状态，只运行一个轮询进程。 |

## 安装与升级

- **Windows**：在上表下载 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。首次在「查词」页点击「下载并准备词库」。应用内只检查 Core 更新，升级桌面端请保存稿件、退出并下载新整包。若曾单独安装 Core，可在「设置 → 本地词库与 Core」查看运行版本，选择「恢复内置」后重启。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **自托管 API 和 Web**：在发布标签的检出目录运行 `./deploy/setup.sh`。加上 `--with-web --web-origin https://wuwaterm.example` 可安装网页，请换成自己的 HTTPS 地址并配置认证反向代理。根路径与路径前缀分别选用对应的发布包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram**：准备自己的 bot token，运行 `./deploy/setup.sh --with-telegram`。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库**：从 3.8 升到 4.0 或从 0.41.0 及更早版本升级 Core 到 0.42.0 或更高版本，本地网页状态栏出现提示时点击「更新数据」，Windows 0.28.0／0.29.0 首次启动或单独更新 Core 0.42.0 或更高版本后按顶部提示点击「更新本地词库」；若没有提示且运行的是更旧的独立 Core，先在「设置 → 本地词库与 Core」点「恢复内置」并重启（0.27.0 单独安装 Core 0.42.0 或更高版本并重启后到「设置 → 本地词库与 Core」点击「更新本地词库」），自托管按[升级步骤](self-hosting.md#upgrade)先备份再完整重建双库（旧 4.0 双库仍可启动，但 `deploy/vps-update.sh --runtime-only` 会拒绝旧 `knowledge.db`）；已是 0.42.0／0.43.0 建好的 4.0 双库升级到 1.0.0 无需重建。更换客户端前请先保存稿件，导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
