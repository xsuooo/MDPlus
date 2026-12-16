# 开发与质量检查

## 标准回归命令

### 1. Rust 核心（`native-core/`）

```powershell
cargo fmt --manifest-path native-core/Cargo.toml --all -- --check
cargo clippy --manifest-path native-core/Cargo.toml --locked --all-targets -- -D warnings
cargo test --manifest-path native-core/Cargo.toml --locked
```

### 2. 原生 Qt 全量单测（`tests/`）

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
.\.build\venv\Scripts\python.exe -B -X faulthandler -m unittest discover -s tests -v
```

在真实 Windows 桌面环境下，可额外单独验证窗口边框用例：

```powershell
$env:QT_QPA_PLATFORM = 'windows'
.\.build\venv\Scripts\python.exe -B -X faulthandler -m unittest tests/test_native_writing_shell.py -k test_windows_sizing_frame_and_hit_targets -v
```

### 3. 打包与隔离交付验证

```powershell
.\build-native-installer.ps1 -OutputDirectory .build/installer-local
.\scripts\windows\test-native-delivery.ps1 -InstallerDirectory .build/installer-local -EvidenceDirectory .build/delivery-local
```

## 条件式回归边界

- 改动保存、外改冲突、关闭冻结、恢复或图片资产迁移时，必跑 `tests/test_native_workflows.py`、`tests/test_backend.py`、`tests/test_image_lifetime.py` 与 `native-core` 全量 Rust 测试。
- 改动 `semantic.py`、`editor.py`、`code_cards.py`、`source_editor.py` 时，必跑 `tests/test_document.py`、`tests/test_editor_features.py`、`tests/test_editor_paint.py` 与 `tests/test_native_writing_shell.py`。
- 改动 `positions.py`、`frame_clock.py`、`preferences.py` 时，必跑 `tests/test_positions_performance.py`、`tests/test_frame_clock.py`、`tests/test_adaptive_ui.py` 与 `tests/test_native_preferences.py`。
- 改动导出、公式、图表或字体时，必跑 `tests/test_exports.py`、`tests/test_export_streaming.py`、`tests/test_rendering.py`、`tests/test_rendering_compatibility.py`、`tests/test_animations.py`、`tests/test_fonts.py` 与 `tests/test_native_delivery.py`。
- 改动安装／卸载／关联脚本时，必跑 `tests/test_native_installer.py` 并通过 Windows CI 的安装器交付验收。
