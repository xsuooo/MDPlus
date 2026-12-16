//! Local JSON bridge to the same document/image/recovery implementation as MDPlus.
//! No Tauri, webview, HTTP listener, or independently reimplemented file writer.

mod config;
mod encoding;
mod external_link;
mod image_assets;
mod image_data;
mod image_import;
mod image_stash;
mod owned_file;
mod recovery;
mod safe_files;
mod settings;
mod workspace_fs;

use config::{MAX_HTML_EXPORT_BYTES, MAX_IMAGE_FILE_BYTES, MAX_TEXT_FILE_BYTES};
use encoding::{decode_text, looks_binary};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::Mutex;

include!("core_io.rs");

/// JSON can represent one text byte using six bytes. Keep the bridge above all
/// existing business limits, including independently budgeted HTML exports.
pub const MAX_MESSAGE_BYTES: u64 = 6 * MAX_HTML_EXPORT_BYTES + 16 * 1024 * 1024;

pub const COMMANDS: &[&str] = &[
    "capabilities",
    "read_document",
    "document_revision",
    "write_document",
    "save_image_asset",
    "commit_image_assets",
    "discard_image_assets",
    "stash_image",
    "import_dropped_image",
    "read_stashed_image",
    "discard_stashed_images",
    "export_html",
    "read_image_file",
    "load_settings",
    "save_settings",
    "cache_recovery_image",
    "cache_recovery_document_image",
    "write_recovery_snapshot",
    "list_recovery_snapshots",
    "read_recovery_snapshot",
    "delete_recovery_snapshot",
    "open_external_link",
    "list_workspace_files",
    "reveal_in_explorer",
];

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub id: u64,
    pub command: String,
    #[serde(default = "empty_object")]
    pub params: Value,
}

fn empty_object() -> Value {
    json!({})
}

fn error(code: &str, message: impl Into<String>, write_state: &str) -> Value {
    json!({"code": code, "message": message.into(), "writeState": write_state})
}

fn invalid(message: impl Into<String>) -> Value {
    error("INVALID_REQUEST", message, "unchanged")
}

fn encode<T: Serialize>(value: T) -> Result<Value, Value> {
    serde_json::to_value(value)
        .map_err(|failure| error("ENCODING_ERROR", failure.to_string(), "unknown"))
}

fn string_error(message: String) -> Value {
    error("IO_ERROR", message, "unchanged")
}

fn structured_error<E: Serialize>(failure: E) -> Value {
    serde_json::to_value(failure)
        .unwrap_or_else(|failure| error("ENCODING_ERROR", failure.to_string(), "unknown"))
}

fn parameter<T: DeserializeOwned>(params: &Value, key: &str) -> Result<T, Value> {
    serde_json::from_value(params.get(key).cloned().unwrap_or(Value::Null))
        .map_err(|failure| invalid(format!("invalid {key}: {failure}")))
}

fn optional_list(params: &Value, key: &str) -> Result<Vec<String>, Value> {
    if params.get(key).is_none() {
        Ok(Vec::new())
    } else {
        parameter(params, key)
    }
}

pub struct NativeService {
    data_dir: PathBuf,
    stash: image_stash::ImageStash,
}

impl NativeService {
    /// The caller chooses an explicit profile. No implicit access to Tauri data.
    pub fn new(data_dir: PathBuf) -> Result<Self, String> {
        if !data_dir.is_absolute() {
            return Err("native data directory must be absolute".into());
        }
        if data_dir.exists() {
            let metadata =
                fs::symlink_metadata(&data_dir).map_err(|failure| failure.to_string())?;
            if !metadata.is_dir() || safe_files::is_link(&metadata) {
                return Err("native data directory must be a regular directory".into());
            }
        }
        Ok(Self {
            data_dir,
            stash: image_stash::ImageStash::default(),
        })
    }

    fn recovery_root(&self) -> Result<PathBuf, Value> {
        recovery::prepare_root(&self.data_dir.join("recovery-v1")).map_err(string_error)
    }

    pub fn dispatch(&self, command: &str, params: &Value) -> Result<Value, Value> {
        if !params.is_object() {
            return Err(invalid("params must be an object"));
        }
        match command {
            "capabilities" => Ok(json!({
                "protocolVersion": 1,
                "version": env!("CARGO_PKG_VERSION"),
                "commands": COMMANDS,
                "browserRuntime": false,
                "limits": serde_json::from_str::<Value>(include_str!("../../config/application.json"))
                    .expect("build-validated configuration")["limits"],
            })),
            "read_document" => encode(
                safe_files::read_document(parameter(params, "path")?).map_err(structured_error)?,
            ),
            "document_revision" => encode(
                safe_files::document_revision(parameter(params, "path")?)
                    .map_err(structured_error)?,
            ),
            "write_document" => encode(
                safe_files::write_document(
                    parameter(params, "path")?,
                    parameter(params, "content")?,
                    parameter(params, "expectedRevision")?,
                )
                .map_err(structured_error)?,
            ),
            "save_image_asset" => encode(
                image_assets::save_image_asset_sync(
                    parameter(params, "docPath")?,
                    parameter(params, "filename")?,
                    parameter(params, "dataBase64")?,
                )
                .map_err(structured_error)?,
            ),
            "commit_image_assets" => {
                image_assets::commit_image_assets_sync(parameter(params, "allocationIds")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "discard_image_assets" => {
                image_assets::discard_image_assets_sync(parameter(params, "allocationIds")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "stash_image" => {
                let filename: String = parameter(params, "filename")?;
                let encoded: String = parameter(params, "dataBase64")?;
                let data = image_data::decode_image(&encoded)
                    .map_err(|failure| invalid(failure.to_string()))?;
                encode(
                    self.stash
                        .insert_bytes(
                            &self.data_dir.join("session-image-stash-v1"),
                            &filename,
                            &data,
                        )
                        .map_err(structured_error)?,
                )
            }
            "import_dropped_image" => {
                let path: String = parameter(params, "path")?;
                encode(
                    image_import::import_into_stash(
                        &self.stash,
                        &self.data_dir.join("session-image-stash-v1"),
                        Path::new(&path),
                    )
                    .map_err(string_error)?,
                )
            }
            "read_stashed_image" => {
                let key: String = parameter(params, "key")?;
                encode(self.stash.read_image(&key).map_err(string_error)?)
            }
            "discard_stashed_images" => {
                self.stash
                    .discard_images(parameter(params, "keys")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "export_html" => {
                export_html_sync(parameter(params, "path")?, parameter(params, "content")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "read_image_file" => encode(
                read_image_file_sync(
                    parameter(params, "docPath")?,
                    parameter(params, "relativePath")?,
                )
                .map_err(string_error)?,
            ),
            "load_settings" => encode(
                settings::read_settings(&self.data_dir.join("mdplus-settings.json"))
                    .map_err(string_error)?,
            ),
            "save_settings" => encode(
                settings::persist_settings(
                    &self.data_dir.join("mdplus-settings.json"),
                    parameter(params, "values")?,
                    parameter(params, "expectedRevision")?,
                )
                .map_err(structured_error)?,
            ),
            "cache_recovery_image" => {
                let root = self.recovery_root()?;
                encode(
                    recovery::cache_stashed_image(
                        &root,
                        &self.stash,
                        &parameter::<String>(params, "id")?,
                        &parameter::<String>(params, "key")?,
                        &parameter::<String>(params, "stashKey")?,
                        &optional_list(params, "retainedKeys")?,
                    )
                    .map_err(string_error)?,
                )
            }
            "cache_recovery_document_image" => {
                let root = self.recovery_root()?;
                encode(
                    recovery::cache_document_image(
                        &root,
                        &parameter::<String>(params, "id")?,
                        &parameter::<String>(params, "key")?,
                        Path::new(&parameter::<String>(params, "docPath")?),
                        Path::new(&parameter::<String>(params, "relativePath")?),
                        &parameter::<String>(params, "digest")?,
                        &optional_list(params, "retainedKeys")?,
                    )
                    .map_err(string_error)?,
                )
            }
            "write_recovery_snapshot" => {
                let root = self.recovery_root()?;
                encode(
                    recovery::save_snapshot(
                        &root,
                        parameter(params, "snapshot")?,
                        &optional_list(params, "retainedKeys")?,
                    )
                    .map_err(string_error)?,
                )
            }
            "list_recovery_snapshots" => {
                let root = self.recovery_root()?;
                encode(
                    recovery::list_snapshots(&root, &optional_list(params, "activeIds")?)
                        .map_err(string_error)?,
                )
            }
            "read_recovery_snapshot" => {
                let root = self.recovery_root()?;
                encode(
                    recovery::read_snapshot_by_id(&root, &parameter::<String>(params, "id")?)
                        .map_err(string_error)?,
                )
            }
            "delete_recovery_snapshot" => {
                let root = self.recovery_root()?;
                recovery::delete_snapshot(&root, &parameter::<String>(params, "id")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "list_workspace_files" => encode(
                workspace_fs::scan_workspace_markdown(&parameter::<String>(params, "root")?)
                    .map_err(string_error)?,
            ),
            "reveal_in_explorer" => {
                workspace_fs::reveal_in_explorer_sync(&parameter::<String>(params, "path")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            "open_external_link" => {
                external_link::open_external_link(parameter(params, "url")?)
                    .map_err(string_error)?;
                Ok(Value::Null)
            }
            _ => Err(invalid(format!("unknown native command: {command}"))),
        }
    }

    pub fn handle(&self, request: Request) -> Value {
        match self.dispatch(&request.command, &request.params) {
            Ok(result) => json!({"id": request.id, "result": result}),
            Err(failure) => json!({"id": request.id, "error": failure}),
        }
    }
}

#[cfg(test)]
mod image_asset_tests;
#[cfg(test)]
mod safe_files_tests;

#[cfg(test)]
mod bridge_tests {
    use super::*;

    #[test]
    fn request_and_error_preserve_the_business_contract() {
        let root = tempfile::tempdir().unwrap();
        let service = NativeService::new(root.path().to_owned()).unwrap();
        let document = root.path().join("中文.md");
        let request = json!({"path": document, "content": "local", "expectedRevision": null});
        let receipt = service.dispatch("write_document", &request).unwrap();
        fs::write(&document, "external").unwrap();
        let failure = service
            .dispatch(
                "write_document",
                &json!({"path": document, "content": "changed", "expectedRevision": receipt["revision"]}),
            )
            .unwrap_err();
        assert_eq!(failure["code"], "CONFLICT");
        assert_eq!(failure["writeState"], "unchanged");
        assert!(Path::new(failure["recoveryPath"].as_str().unwrap()).is_file());
        assert_eq!(fs::read_to_string(document).unwrap(), "external");
        assert!(service.dispatch("read_document", &Value::Null).is_err());
        assert!(service.dispatch("unknown", &json!({})).is_err());
    }

    #[test]
    fn profile_is_explicit_and_loading_missing_settings_does_not_write() {
        let root = tempfile::tempdir().unwrap();
        let profile = root.path().join("profile");
        let service = NativeService::new(profile.clone()).unwrap();
        let settings = service.dispatch("load_settings", &json!({})).unwrap();
        assert_eq!(settings["values"], json!({}));
        assert!(!profile.exists());
        assert!(NativeService::new(PathBuf::from("relative")).is_err());
    }
}
