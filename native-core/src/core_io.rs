// Shared document/image I/O for both desktop hosts.
fn create_temp_file(target: &Path) -> io::Result<(File, PathBuf)> {
    let parent = target.parent().unwrap_or_else(|| Path::new("."));
    let name = target
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("mdplus");
    let pid = std::process::id();

    for attempt in 0..100u32 {
        let candidate = parent.join(format!(".{name}.mdplus-{pid}-{attempt}.tmp"));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&candidate)
        {
            Ok(file) => return Ok((file, candidate)),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }

    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "unable to allocate a unique temporary file",
    ))
}

#[cfg(windows)]
fn replace_file(temp: &Path, target: &Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::ReplaceFileW;

    if target.exists() {
        let target_w: Vec<u16> = target
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let temp_w: Vec<u16> = temp
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let result = unsafe {
            ReplaceFileW(
                target_w.as_ptr(),
                temp_w.as_ptr(),
                std::ptr::null(),
                0, // ReplaceFileW does not support WRITE_THROUGH.
                std::ptr::null(),
                std::ptr::null(),
            )
        };
        if result == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    } else {
        fs::rename(temp, target)
    }
}

#[cfg(not(windows))]
fn replace_file(temp: &Path, target: &Path) -> io::Result<()> {
    fs::rename(temp, target)
}

fn write_file_atomic(path: &Path, content: &[u8]) -> io::Result<()> {
    let (mut temp_file, temp_path) = create_temp_file(path)?;
    let result = (|| {
        temp_file.write_all(content)?;
        temp_file.sync_all()?;
        drop(temp_file);
        replace_file(&temp_path, path)
    })();

    if result.is_err() {
        let _ = fs::remove_file(&temp_path);
    }
    result
}

fn validate_html_export(path: &Path, byte_length: u64) -> Result<(), String> {
    if !path
        .extension()
        .is_some_and(|extension| extension.eq_ignore_ascii_case("html"))
    {
        return Err("HTML export requires an .html target".into());
    }
    if byte_length > MAX_HTML_EXPORT_BYTES {
        return Err("HTML export exceeds the configured HTML-export limit".into());
    }
    Ok(())
}

/// HTML includes bundled fonts and base64 images; its independent budget must
/// apply to revision reads and backup verification as well as to input bytes.
fn export_html_sync(path: String, content: String) -> Result<(), String> {
    validate_html_export(Path::new(&path), content.len() as u64)?;
    let target = safe_files::revision_with_limit(path, MAX_HTML_EXPORT_BYTES)
        .map_err(|error| error.message)?;
    safe_files::write_text_with_limit(target.path, content, target.revision, MAX_HTML_EXPORT_BYTES)
        .map(|_| ())
        .map_err(|error| error.message)
}

#[cfg(feature = "tauri-host")]
#[tauri::command]
async fn export_html(path: String, content: String) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || export_html_sync(path, content))
        .await
        .map_err(|error| format!("HTML 导出任务失败：{error}"))?
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
struct ImageFile {
    path: String,
    mime: &'static str,
    data_base64: String,
}

fn document_image_path(doc_path: &Path, relative_path: &Path) -> Result<PathBuf, String> {
    if relative_path
        .components()
        .any(|component| matches!(component, Component::Prefix(_) | Component::RootDir))
    {
        return Err("image reference must be a relative path".to_owned());
    }
    let document = safe_files::target_path(doc_path).map_err(|error| error.message)?;
    if !document.is_file() {
        return Err("image references require an existing regular document".into());
    }
    let directory = document
        .parent()
        .ok_or("document has no parent directory")?;
    let image = fs::canonicalize(directory.join(relative_path)).map_err(|e| e.to_string())?;
    // Canonicalization also resolves symlinks and Windows junctions before the boundary check.
    if !image.starts_with(directory) {
        return Err("image reference is outside the document directory".to_owned());
    }
    Ok(image)
}

fn is_svg(bytes: &[u8]) -> bool {
    use quick_xml::events::Event;

    let Ok(text) = std::str::from_utf8(bytes) else {
        return false;
    };
    let mut reader = quick_xml::Reader::from_str(text);
    let mut root_seen = false;
    let mut depth = 0usize;
    loop {
        match reader.read_event() {
            Ok(Event::Start(tag)) => {
                if depth == 0 && (root_seen || tag.name().as_ref() != b"svg") {
                    return false;
                }
                root_seen = true;
                depth += 1;
            }
            Ok(Event::Empty(tag)) if depth == 0 => {
                if root_seen || tag.name().as_ref() != b"svg" {
                    return false;
                }
                root_seen = true;
            }
            Ok(Event::End(_)) => {
                let Some(next_depth) = depth.checked_sub(1) else {
                    return false;
                };
                depth = next_depth;
            }
            Ok(Event::DocType(_)) | Err(_) => return false,
            Ok(Event::Text(text)) if depth == 0 => {
                if text.iter().any(|byte| !byte.is_ascii_whitespace()) {
                    return false;
                }
            }
            Ok(Event::CData(_) | Event::GeneralRef(_)) if depth == 0 => return false,
            Ok(Event::Eof) => return root_seen && depth == 0,
            Ok(_) => {}
        }
    }
}

fn image_mime(path: &Path, bytes: &[u8]) -> Result<&'static str, String> {
    let extension = path
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let expected = match extension.as_str() {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "svg" if is_svg(bytes) => return Ok("image/svg+xml"),
        _ => return Err("unsupported or invalid image file".to_owned()),
    };
    match infer::get(bytes) {
        Some(kind) if kind.mime_type() == expected => Ok(expected),
        _ => Err("image content does not match its extension".to_owned()),
    }
}

/// Only read supported images inside the directory of the user-opened document,
/// and never more than the image size limit.
fn read_document_image(
    doc_path: &Path,
    relative_path: &Path,
) -> Result<(PathBuf, &'static str, Vec<u8>), String> {
    let path = document_image_path(doc_path, relative_path)?;
    let file = File::open(&path).map_err(|e| e.to_string())?;
    let metadata = file.metadata().map_err(|e| e.to_string())?;
    if !metadata.is_file() {
        return Err("path is not a regular file".to_owned());
    }
    if metadata.len() > MAX_IMAGE_FILE_BYTES {
        return Err(format!(
            "image exceeds the {} byte limit",
            MAX_IMAGE_FILE_BYTES
        ));
    }
    let mut data = Vec::new();
    file.take(MAX_IMAGE_FILE_BYTES + 1)
        .read_to_end(&mut data)
        .map_err(|e| e.to_string())?;
    if data.len() as u64 > MAX_IMAGE_FILE_BYTES {
        return Err(format!(
            "image exceeds the {} byte limit",
            MAX_IMAGE_FILE_BYTES
        ));
    }
    let mime = image_mime(&path, &data)?;
    Ok((path, mime, data))
}

fn read_image_file_sync(doc_path: String, relative_path: String) -> Result<ImageFile, String> {
    static IMAGE_READ_IO: Mutex<()> = Mutex::new(());
    let _io = IMAGE_READ_IO.lock().map_err(|_| "图片读取锁不可用")?;
    let (path, mime, data) = read_document_image(Path::new(&doc_path), Path::new(&relative_path))?;
    Ok(ImageFile {
        mime,
        path: path.to_string_lossy().into_owned(),
        data_base64: image_data::encode_image(&data),
    })
}

#[cfg(feature = "tauri-host")]
#[tauri::command]
async fn read_image_file(doc_path: String, relative_path: String) -> Result<ImageFile, String> {
    tauri::async_runtime::spawn_blocking(move || read_image_file_sync(doc_path, relative_path))
        .await
        .map_err(|error| format!("图片读取任务失败：{error}"))?
}

