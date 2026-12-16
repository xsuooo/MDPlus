# MDPlus

Windows 上的原生 Markdown 桌面编辑器，所见即所得（Qt Widgets / PySide6 + Rust 核心，零 WebView2 / 浏览器运行时依赖）。

> [!NOTE]
> 本仓库为全新原生架构仓库，从 **v0.1.0** 重新起步。早期 Tauri / WebView2 版本（v0.3.0 及更早）与迁移期审计记录已归档于 [xsuooo/MDplus-legacy](https://github.com/xsuooo/MDplus-legacy)。

## 核心特性

- **双模式写作**：所见即所得正文与 Markdown 源码随时切换，支持按可见区有界绘制、分段表格排版与独立光标／阅读位置保持
- **文档与数据保护**：独立 Rust 文件服务（`native-core/`）提供编码解码（UTF-8 / UTF-16 BOM / GBK）、`disk revision` 冲突检测、原子写入、自动保存、独立恢复快照（recovery snapshot）与单实例窗口复用
- **写作工具与富媒体**：固定顶部格式栏、H1–H6 与写作快捷键、代码块独立卡片与折行／横滚切换、斜杠命令、表格行列操作、本地图片拖入／粘贴／`assets/` 迁移、异步远程图片预览、离散多选与框选图片放大查看
- **公式、图表与离线导出**：KaTeX → MathML → MathJax SVG 公式链、Merman 原生 Qt SVG 与边线动画、内置 9 个离线字体文件；支持独立离线 HTML 分段导出、原生分页 PDF、系统打印与面向办公软件（WPS 等）的富文本剪贴板复制
- **外观与高刷体验**：七套视觉风格（纸页、夜航、冷光、潮汐、陶土、鸢尾、石墨）× 深浅双色、五种 Windows 窗口材质（Mica / Mica Alt / Acrylic / 液态玻璃 / 纯色）、高刷新率帧时钟与可中断整窗过渡、窄屏／多屏自适应

## 快速开始（Windows 开发环境）

依赖：Windows x64、Python 3.13+（CI 使用 3.15.2）、Node.js 22+、Rust stable 与 Windows C++ 构建工具。

```powershell
# 准备 Python 虚拟环境、离线字体、Markdown 图片解析工具与 Rust Release 核心
.\setup.ps1

# 启动 MDPlus
.\run.ps1
```

## 测试与构建

```powershell
# Rust 核心格式、静态检查与单测
cargo fmt --manifest-path native-core/Cargo.toml --all -- --check
cargo clippy --manifest-path native-core/Cargo.toml --locked --all-targets -- -D warnings
cargo test --manifest-path native-core/Cargo.toml --locked

# 原生 Qt 全量回归（offscreen）
$env:QT_QPA_PLATFORM = 'offscreen'
.\.build\venv\Scripts\python.exe -B -X faulthandler -m unittest discover -s tests -v

# 构建独立目录包（输出至 .build/package/MDPlus/MDPlus.exe）
.\build-native.ps1

# 构建 NSIS 安装器（需要 makensis.exe，输出 MDPlus_0.1.0_x64-setup.exe）
.\build-native-installer.ps1
```

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `mdplus_native/` | Qt Widgets 桌面应用与编辑器主模块 |
| `native-core/` | 独立 Rust JSON-stdio 文件、图片资产、设置与恢复核心 |
| `tools/source-tools/` | GFM / Math 图片引用解析与区间改写构建工具 |
| `config/` | 共享容量上限与超时配置（`application.json`） |
| `assets/` | 离线字体（`fonts/`）、字体授权（`font-licenses/`）与应用图标（`icons/`） |
| `tests/` | 原生 Qt、编辑器绘制、工作流、导出与安装脚本回归测试 |
| `scripts/windows/` | Windows 安装器隔离安装／升级／导出／卸载交付验收脚本 |
| `docs/` | 架构规则、开发质量检查与 Rust 核心 IPC 契约 |

## 文档

- [架构与状态规则](docs/architecture.md)
- [开发与质量检查](docs/development-quality.md)
- [Rust 核心 IPC 契约](docs/ipc.md)
- [领域术语表](GLOSSARY.md)
- [更新日志](CHANGELOG.md)

## 许可证

MIT。内置字体来源、版权与许可详见 [assets/font-licenses/README.txt](assets/font-licenses/README.txt)。
