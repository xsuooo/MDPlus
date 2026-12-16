# MDPlus 原生架构与状态规则

## 分层职责

- **界面与编辑层（`mdplus_native/`）**：Qt Widgets 主窗（`application.py`）、文档页与双模式编辑器（`app.py`、`editor.py`、`source_editor.py`、`semantic.py`、`editing.py`、`code_cards.py`、`dialogs.py`）、工作流与异步调度（`workflows.py`）、图片生命周期与远程预览（`images.py`、`image_data.py`、`remote_images.py`、`media.py`）、公式／图表渲染与动画（`rendering.py`、`svg.py`）、离线导出与打印（`exporting.py`）、字体与外观（`fonts.py`、`preferences.py`、`studio.py`、`frame_clock.py`、`theme_transition.py`）、位置与统计（`positions.py`）、宿主与路径（`host.py`、`paths.py`）。
- **原生文件核心（`native-core/`）**：独立 Rust 进程，通过 stdin/stdout 换行分隔 JSON 协议处理文稿读写、`disk revision` 条件写入、图片暂存与 `assets/` 原子提交、设置读写、崩溃恢复快照与工作区遍历。
- **图片引用解析工具（`tools/source-tools/`）**：通过 esbuild 打包 micromark GFM + Math 语法为单文件 `source-tools.cjs`，保证源码与正文图片引用改写区间精确一致。

## 七条核心状态规则

1. **活跃编辑器是正文事实来源**：`DocumentPage` 当前激活的 rich / source 实例提供实时内容；保存、关闭、导出与模式切换前先提交可提交编辑状态。
2. **同步内容与 `content_version`**：编辑和外改重载推进 `Runtime.content_version`；保存冻结文本与版本，成功后仅推进该对应基线，期间新输入继续保持未保存。
3. **异步结果重新核验**：I/O、恢复、图片与目录任务返回时核验页身份、`Runtime.epoch`、`content_version`、`mode_epoch` 或 `recovery_generation`，过期结果一律丢弃。
4. **保存与关闭独立**：每页拥有独立保存队列；最终关闭在同一次主线程调用内完成最后一次核验与编辑器只读冻结，再等待后台任务结束。
5. **`autosave paused` 与 `preserve_local`**：外改冲突触发自动保存暂停，手动保存仍可进入冲突核验；`preserve_local` 保障 `dirty=false` 的本地版本受保护。
6. **`image token` 生命周期**：富文档与撤销历史持有 `mdplus-image:` token，写盘时映射为 `disk url`；页关闭时主动释放像素缓存，其他页撤销资源保持完好。
7. **每标签独立编辑器**：每个 `DocumentPage` 持有独立的 rich / source 文档实例、资源字典与 `Runtime`，不跨标签共享可变状态。

## 已知待完成实体设备验收项

- 实体混合 DPI 双屏移动及中文 IME 候选框跟随
- 微软桌面 Word（`WINWORD.EXE`）普通与纯文本粘贴复核
- 实体物理打印机出纸排版核对
