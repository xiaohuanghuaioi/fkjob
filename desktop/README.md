# FKJOB 桌面版

桌面版沿用 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 Electron 和内置运行时结构。Electron 打开 FKJOB 界面，PyInstaller 将 Python API 连同运行依赖打包。用户安装后双击 FKJOB 即可打开。连接 BOSS、猎聘或生成 PDF 时需要本机安装 Google Chrome。

安装后在「设置」配置模型，在「资料库」导入自己的 Markdown 简历或项目资料，再连接招聘平台。任务、资料、模型设置和专用浏览器配置保存在各自电脑的应用数据目录。桌面版首次运行使用独立的工作区，原网页版本的数据需另行迁移。外部网站链接在默认浏览器中打开。退出桌面应用会停止内置后端，到期未执行的本地任务须等应用再次运行。

| 平台 | 安装包 | 数据目录 |
| --- | --- | --- |
| macOS Apple Silicon / Intel | 对应架构的 DMG | `~/Library/Application Support/FKJOB/workspace` |
| Windows x64 | NSIS EXE | `%APPDATA%\FKJOB\workspace` |

当前构建用于内部试装。macOS 是临时签名，未提交 Apple 公证。Windows 安装程序未做发布签名。

## GitHub Actions 构建

将代码提交到仓库后，在 **Actions → Build FKJOB desktop → Run workflow** 启动构建。也可以推送 `v*` 标签。每种架构在原生 runner 上构建内置 Python 后端并执行启动、访问校验、中文 Markdown 导入和关闭检查。从构建记录的 **Artifacts** 下载相应安装包。

## 本地构建

需要与目标平台和架构相同的构建机器、Node 24、pnpm 12 和 uv。安装包用户无需安装这些构建工具。

```sh
uv python install 3.12
pnpm --dir frontend install --frozen-lockfile
npm --prefix desktop ci
npm --prefix desktop run dist
```

安装包输出到 `desktop/dist/`。构建输入为前端构建文件、应用代码、浏览器适配器和 Python 运行依赖。安装包不包含开发机的 `backend/data/`、模型密钥、浏览器登录状态或用户资料。

应用图标的源稿是 `assets/icon.svg`。`package.json` 的 `build.mac.icon` 和 `build.win.icon` 分别指向从源稿生成的 `assets/icon.icns` 和 `assets/icon.ico`。Windows 的 NSIS 安装程序也使用应用图标。更新 Logo 后，重新生成这两个图标文件再打包。
