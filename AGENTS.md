## Repository overview

MDPlus is a native Windows Markdown desktop editor built with Qt Widgets / PySide6 (`mdplus_native/`) and a standalone Rust JSON-stdio core (`native-core/`).

### Issue tracker

GitHub Issues on `xsuooo/MDPlus`, driven through the `gh` CLI.

### Domain & quality docs

- Root glossary: `GLOSSARY.md`
- Architecture & 7 state rules: `docs/architecture.md`
- Quality & conditional regression checks: `docs/development-quality.md`
- Rust core IPC contract: `docs/ipc.md`

### Verification baseline

- Rust core: `cargo fmt --manifest-path native-core/Cargo.toml --all -- --check`, `cargo clippy --manifest-path native-core/Cargo.toml --locked --all-targets -- -D warnings`, `cargo test --manifest-path native-core/Cargo.toml --locked`
- Python / Qt suite: `$env:QT_QPA_PLATFORM='offscreen'; .\.build\venv\Scripts\python.exe -B -X faulthandler -m unittest discover -s tests`
