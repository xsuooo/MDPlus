use serde::Serialize;
use std::fs;
use std::path::{Path, PathBuf};

const MAX_SCAN_DEPTH: usize = 6;
const MAX_WORKSPACE_FILES: usize = 500;

const IGNORED_DIRS: &[&str] = &[
    ".git",
    ".hg",
    ".svn",
    ".vs",
    ".vscode",
    ".idea",
    "node_modules",
    "target",
    "dist",
    "build",
    "assets",
];

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceFileEntry {
    pub path: String,
    pub relative_path: String,
    pub name: String,
}

fn strip_extended_prefix(path: &Path) -> String {
    let raw = path.to_string_lossy();
    #[cfg(windows)]
    {
        if let Some(unc) = raw.strip_prefix(r"\\?\UNC\") {
            return format!(r"\\{unc}");
        }
        if let Some(rest) = raw.strip_prefix(r"\\?\") {
            return rest.to_string();
        }
    }
    raw.into_owned()
}

fn validate_raw_path(raw: &str) -> Result<(), String> {
    if raw.trim().is_empty() {
        return Err("路径不能为空".into());
    }
    if raw.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("路径包含无效控制字符".into());
    }
    if !Path::new(raw).is_absolute() {
        return Err("路径必须为绝对路径".into());
    }
    Ok(())
}

fn is_markdown_file(path: &Path) -> bool {
    path.extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("md") || ext.eq_ignore_ascii_case("markdown"))
}

fn should_skip_dir(name: &str) -> bool {
    name.starts_with('.')
        || IGNORED_DIRS
            .iter()
            .any(|ignored| name.eq_ignore_ascii_case(ignored))
}

fn collect_markdown_files(
    root: &Path,
    current: &Path,
    depth: usize,
    entries: &mut Vec<WorkspaceFileEntry>,
) -> Result<(), String> {
    if depth > MAX_SCAN_DEPTH || entries.len() >= MAX_WORKSPACE_FILES {
        return Ok(());
    }
    let read_dir = match fs::read_dir(current) {
        Ok(dir) => dir,
        Err(_) if depth > 0 => return Ok(()),
        Err(err) => return Err(format!("无法读取目录: {err}")),
    };

    let mut subdirs: Vec<PathBuf> = Vec::new();
    let mut files: Vec<PathBuf> = Vec::new();

    for entry in read_dir.flatten() {
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        // Never traverse symlinks so folder scans cannot loop or escape root.
        if file_type.is_symlink() {
            continue;
        }
        let path = entry.path();
        if file_type.is_dir() {
            let name = entry.file_name();
            if should_skip_dir(&name.to_string_lossy()) {
                continue;
            }
            subdirs.push(path);
        } else if file_type.is_file() && is_markdown_file(&path) {
            files.push(path);
        }
    }

    files.sort_by(|a, b| {
        a.to_string_lossy()
            .to_lowercase()
            .cmp(&b.to_string_lossy().to_lowercase())
    });
    subdirs.sort_by(|a, b| {
        a.to_string_lossy()
            .to_lowercase()
            .cmp(&b.to_string_lossy().to_lowercase())
    });

    for file in files {
        if entries.len() >= MAX_WORKSPACE_FILES {
            return Ok(());
        }
        let Ok(rel) = file.strip_prefix(root) else {
            continue;
        };
        let relative_path = rel.to_string_lossy().replace('\\', "/");
        let name = file
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| relative_path.clone());
        entries.push(WorkspaceFileEntry {
            path: strip_extended_prefix(&file),
            relative_path,
            name,
        });
    }

    for subdir in subdirs {
        if entries.len() >= MAX_WORKSPACE_FILES {
            return Ok(());
        }
        collect_markdown_files(root, &subdir, depth + 1, entries)?;
    }
    Ok(())
}

pub fn scan_workspace_markdown(root: &str) -> Result<Vec<WorkspaceFileEntry>, String> {
    validate_raw_path(root)?;
    let canonical = fs::canonicalize(root).map_err(|err| format!("无法访问目录: {err}"))?;
    if !canonical.is_dir() {
        return Err("所选路径不是有效文件夹".into());
    }
    let mut entries = Vec::new();
    collect_markdown_files(&canonical, &canonical, 0, &mut entries)?;
    Ok(entries)
}

#[cfg(feature = "tauri-host")]
#[tauri::command]
pub async fn list_workspace_files(root: String) -> Result<Vec<WorkspaceFileEntry>, String> {
    tauri::async_runtime::spawn_blocking(move || scan_workspace_markdown(&root))
        .await
        .map_err(|error| format!("工作区扫描任务失败：{error}"))?
}

fn validate_reveal_target(path: &str) -> Result<PathBuf, String> {
    validate_raw_path(path)?;
    let canonical = fs::canonicalize(path).map_err(|err| format!("文件不存在或无法访问: {err}"))?;
    if !canonical.is_file() && !canonical.is_dir() {
        return Err("目标既不是文件也不是目录".into());
    }
    Ok(canonical)
}

#[cfg(windows)]
fn launch_explorer(target: &Path) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    let display = strip_extended_prefix(target);
    let mut cmd = Command::new("explorer.exe");
    if target.is_file() {
        // Passing `/select,<path>` as a single raw argument avoids cmd.exe parsing.
        cmd.raw_arg(format!("/select,\"{}\"", display.replace('"', "")));
    } else {
        cmd.arg(display);
    }
    cmd.spawn()
        .map(|_| ())
        .map_err(|err| format!("无法打开资源管理器: {err}"))
}

#[cfg(not(windows))]
fn launch_explorer(_target: &Path) -> Result<(), String> {
    Err("仅 Windows 支持在资源管理器中显示".into())
}

#[cfg(feature = "tauri-host")]
#[tauri::command]
pub async fn reveal_in_explorer(path: String) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || reveal_in_explorer_sync(&path))
        .await
        .map_err(|error| format!("打开资源管理器任务失败：{error}"))?
}

pub(crate) fn reveal_in_explorer_sync(path: &str) -> Result<(), String> {
    let target = validate_reveal_target(path)?;
    launch_explorer(&target)
}

#[cfg(test)]
mod tests {
    use super::{scan_workspace_markdown, validate_reveal_target};
    use std::fs;

    #[test]
    fn lists_only_markdown_files_and_skips_ignored_directories() {
        let dir =
            std::env::temp_dir().join(format!("mdplus-workspace-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("notes")).unwrap();
        fs::create_dir_all(dir.join("node_modules/pkg")).unwrap();
        fs::create_dir_all(dir.join(".git")).unwrap();
        fs::create_dir_all(dir.join("assets")).unwrap();
        fs::write(dir.join("README.md"), "# Root").unwrap();
        fs::write(dir.join("notes/guide.markdown"), "# Guide").unwrap();
        fs::write(dir.join("notes/ignore.txt"), "text").unwrap();
        fs::write(dir.join("node_modules/pkg/dep.md"), "# Dep").unwrap();
        fs::write(dir.join(".git/hidden.md"), "# Hidden").unwrap();
        fs::write(dir.join("assets/img.md"), "# Asset").unwrap();

        let entries = scan_workspace_markdown(&dir.to_string_lossy()).unwrap();
        let rels: Vec<&str> = entries.iter().map(|e| e.relative_path.as_str()).collect();
        assert_eq!(rels, vec!["README.md", "notes/guide.markdown"]);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_invalid_workspace_and_reveal_paths() {
        assert!(scan_workspace_markdown("").is_err());
        assert!(scan_workspace_markdown("relative/path").is_err());
        assert!(scan_workspace_markdown("C:\\bad\0path").is_err());
        assert!(validate_reveal_target("relative/file.md").is_err());
        assert!(validate_reveal_target("C:\\definitely-missing-mdplus-file-99999.md").is_err());
    }
}
