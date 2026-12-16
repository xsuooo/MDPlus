# Changelog

## [0.1.0] - 2026-12-16

### Initial Native Release Baseline

- 独立全新原生架构仓库：基于 **Qt Widgets / PySide6 + Rust JSON 文件核心（`native-core`）**，完全移除 WebView2 与浏览器运行时。
- 完整正文所见即所得与 Markdown 源码双模式编辑，覆盖表格分段（`table_bands`）与视口有界绘制、代码块独立控制条与折行／横滚切换、本地化保存确认弹窗、窄屏／多屏自适应与工具栏溢出、帧时钟与滚轮平滑接管、增量统计与 UTF-16 代理对锚点恢复。
- 独立 Rust 文件核心涵盖 UTF-8 / UTF-16 BOM / GBK 解码、`disk revision` 外改冲突检测、原子写盘、图片暂存与 `assets/` 迁移、崩溃恢复快照与工作区扫描。
- 离线字体、KaTeX → MathJax SVG 公式、Merman 图表与原生边线动画、独立 HTML 分段导出、原生分页 PDF、打印与富文本复制。
- Windows 自包含目录包与 NSIS 安装器（`MDPlus_0.1.0_x64-setup.exe`），数据目录与文件关联 ProgId 与历史 Tauri v0.3.0 保持隔离。
