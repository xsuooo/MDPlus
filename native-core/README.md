# MDPlus 原生核心

`mdplus-native-core` 是 Qt 宿主调用的本地 Rust 进程，不依赖 Tauri、WebView2 或网络服务。它直接编译 `src-tauri/src/` 的文稿、图片、恢复和设置核心；两种宿主共用相同的安全文件实现与容量配置。

## 构建和运行

```powershell
cargo build --manifest-path native-core/Cargo.toml --release --locked
.\native-core\target\release\mdplus-native-core.exe --data-dir "D:\MDPlus-profile"
```

Qt 通过 `prototypes/native-qt/mdplus_native/backend.py` 的 `NativeBackend(data_dir)` 启动并管理进程。没有隐式读取正式版用户数据；调用方必须传入资料目录。封装支持 `MDPLUS_NATIVE_CORE` 指定可执行文件，也会查找本目录的 release 和 debug 构建。

每个 UTF-8 JSON 请求／响应独占一行，`id` 用来核对回执。参数和返回值沿用正式版 camelCase 契约：

```json
{
  "id": 1,
  "command": "write_document",
  "params": {
    "path": "D:\\notes\\draft.md",
    "content": "# 文稿\n",
    "expectedRevision": null
  }
}
```

成功响应为 `{"id":1,"result":...}`，失败响应为 `{"id":1,"error":...}`。`capabilities` 返回命令目录、协议版本和共享业务容量。上面的格式化示例用于阅读，实际传输为单行。

文件写失败保留 `code`、`writeState`、`recoveryPath`、`backupPath` 和 `actualRevision`。只有 `CONFLICT` 且 `writeState=unchanged` 才能依据业务规则重新读取；不得把超时、断管或进程退出当成“没有写入”。Python 封装在这些不确定情况下将后端标记为失败，不自动重启或重放请求，以免丢失图片暂存／分配身份或重复写入。

图片 stash、尚未提交的 assets 分配和它们的所有权句柄属于同一后端进程。Qt 必须在保存结果确定后调用提交／丢弃操作；恢复副本与进程内 stash 是独立的生命周期。

## 模块边界

- `src/lib.rs`：协议校验、固定资料目录和共享核心命令路由。
- `src/main.rs`：有上限的 stdin/stdout 传输，关闭 stdin 后退出。
- `src-tauri/src/core_io.rs`：两个宿主共用的原子辅助写入、HTML 输出、图片路径边界和图像识别。
- 其他共享模块继续位于 `src-tauri/src/`。Tauri 宏、宿主状态和异步包装受 `tauri-host` feature 控制；原生产 crate 默认启用该 feature。
- `config/application.json`：唯一业务容量来源。传输上限覆盖 JSON 最坏转义后的既有 HTML 容量，文稿、图片、恢复和设置仍各自执行原来的较小限额。

## 验证

```powershell
cargo test --manifest-path native-core/Cargo.toml --locked --lib -- --test-threads=1
& ".\.audit\native-qt\venv\Scripts\python.exe" -m unittest discover -s ".\prototypes\native-qt\tests" -p test_backend.py -v
cargo check --manifest-path src-tauri/Cargo.toml --locked
```

Rust 套件直接复用原来的文件、图片、恢复、设置和工作区回归；Tauri HTTP 图片预览及 Tauri IPC 性能测试仍由正式宿主执行。需要 Windows 符号链接权限的三项测试继续显式标记忽略，普通通过结果不包含这三项。
