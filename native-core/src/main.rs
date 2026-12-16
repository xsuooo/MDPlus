use mdplus_native_core::{NativeService, Request, MAX_MESSAGE_BYTES};
use serde_json::json;
use std::io::{self, BufRead, Read, Write};
use std::path::PathBuf;

fn run() -> Result<(), String> {
    let mut args = std::env::args().skip(1);
    let flag = args.next().ok_or("expected --data-dir PATH")?;
    if flag == "--version" {
        println!("mdplus-native-core {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    if flag != "--data-dir" {
        return Err("expected --data-dir PATH".into());
    }
    let directory = args.next().ok_or("expected --data-dir PATH")?;
    if args.next().is_some() {
        return Err("unexpected native-core argument".into());
    }
    let service = NativeService::new(PathBuf::from(directory))?;
    let stdin = io::stdin();
    let mut input = stdin.lock();
    let stdout = io::stdout();
    let mut output = stdout.lock();
    loop {
        let mut frame = Vec::new();
        let count = input
            .by_ref()
            .take(MAX_MESSAGE_BYTES + 1)
            .read_until(b'\n', &mut frame)
            .map_err(|failure| failure.to_string())?;
        if count == 0 {
            break;
        }
        if count as u64 > MAX_MESSAGE_BYTES {
            return Err("native request exceeds transport limit".into());
        }
        let response = match serde_json::from_slice::<Request>(&frame) {
            Ok(request) => service.handle(request),
            Err(failure) => json!({
                "id": null,
                "error": {
                    "code": "INVALID_REQUEST",
                    "message": failure.to_string(),
                    "writeState": "unchanged"
                }
            }),
        };
        serde_json::to_writer(&mut output, &response).map_err(|failure| failure.to_string())?;
        output
            .write_all(b"\n")
            .and_then(|_| output.flush())
            .map_err(|failure| failure.to_string())?;
    }
    Ok(())
}

fn main() {
    if let Err(failure) = run() {
        eprintln!("{failure}");
        std::process::exit(1);
    }
}
