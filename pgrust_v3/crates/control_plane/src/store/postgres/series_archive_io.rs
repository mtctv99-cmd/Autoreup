use crate::store::artifacts;
use serde_json::Value;
use std::{
    fs,
    io::{self, Read, Write},
    path::{Component, Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
};
use tokio::{io::AsyncReadExt, process::Command, task::spawn_blocking, time::timeout};
use uuid::Uuid;

type Checked<T> = Result<T, String>;
const LIMIT: u64 = 8 * 1024 * 1024 * 1024;
const IO_ERR: &str = "archive filesystem operation failed";
const PROBE: &str = "invalid archive media";

async fn run(
    tool: &'static str,
    dir: Option<&Path>,
    args: &[&str],
    seconds: u64,
) -> Checked<Vec<u8>> {
    let executable = std::env::var_os(if tool == "ffmpeg" {
        "FFMPEG_BIN"
    } else {
        "FFPROBE_BIN"
    })
    .unwrap_or_else(|| tool.into());
    let mut cmd = Command::new(executable);
    if let Some(dir) = dir {
        cmd.current_dir(dir);
    }
    let mut child = cmd
        .args(args)
        .env_remove("FFREPORT")
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| format!("{tool} unavailable"))?;
    timeout(Duration::from_secs(seconds), async {
        let mut bytes = Vec::new();
        let mut stream = child.stdout.take().ok_or(IO_ERR)?.take(65537);
        stream.read_to_end(&mut bytes).await.map_err(|_| IO_ERR)?;
        if bytes.len() > 65536 || !child.wait().await.map_err(|_| IO_ERR)?.success() {
            return Err(format!("{tool} failed"));
        }
        Ok(bytes)
    })
    .await
    .map_err(|_| format!("{tool} timed out"))?
}

pub(super) async fn preflight() -> Checked<()> {
    for tool in ["ffmpeg", "ffprobe"] {
        run(tool, None, &["-version"], 10).await?;
    }
    Ok(())
}

fn parse(data: &[u8]) -> Checked<(Value, f64)> {
    let v: Value = serde_json::from_slice(data).map_err(|_| PROBE)?;
    let streams = v["streams"].as_array().ok_or(PROBE)?;
    let duration = v["format"]["duration"]
        .as_str()
        .and_then(|s| s.parse::<f64>().ok())
        .filter(|d| d.is_finite() && *d > 0.)
        .ok_or(PROBE)?;
    if streams.is_empty()
        || streams.len() > 2
        || streams[0]["codec_type"] != "video"
        || (streams.len() == 2 && streams[1]["codec_type"] != "audio")
        || streams
            .iter()
            .any(|s| !s["codec_name"].is_string() || !s["time_base"].is_string())
    {
        return Err(PROBE.into());
    }
    Ok((v["streams"].clone(), duration))
}
async fn probe(dir: &Path, name: &str) -> Checked<(Value, f64)> {
    parse(&run("ffprobe",Some(dir),&["-v","error","-protocol_whitelist","file","-f","mov","-show_data_hash","sha256","-show_entries","format=duration:stream=codec_type,codec_name,codec_tag_string,profile,level,width,height,pix_fmt,sample_aspect_ratio,time_base,sample_rate,channels,channel_layout,sample_fmt,extradata_hash,color_range,color_space,color_transfer,color_primaries","-of","json",name],60).await?)
}
fn directory(root: &Path, key: &str, create: bool) -> Checked<PathBuf> {
    let id = key
        .strip_prefix("series-repairs/")
        .and_then(|k| k.strip_suffix("/full.mp4"))
        .ok_or(IO_ERR)?;
    if Uuid::parse_str(id).map_err(|_| IO_ERR)?.to_string() != id {
        return Err(IO_ERR.into());
    }
    let parent = root.join("series-repairs");
    if create {
        match fs::create_dir(&parent) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(_) => return Err(IO_ERR.into()),
        }
    }
    let dir = parent.join(id);
    for path in [&parent, &dir] {
        if create && path == &dir {
            let mut builder = fs::DirBuilder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            builder.create(path).map_err(|_| IO_ERR)?;
            continue;
        }
        let meta = fs::symlink_metadata(path).map_err(|_| IO_ERR)?;
        if !meta.is_dir() || meta.is_symlink() {
            return Err(IO_ERR.into());
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            if meta.file_attributes() & 0x400 != 0 {
                return Err(IO_ERR.into());
            }
        }
    }
    Ok(dir)
}
struct Work {
    dir: PathBuf,
    count: usize,
    keep: bool,
}
impl Drop for Work {
    fn drop(&mut self) {
        for i in 0..self.count {
            let _ = fs::remove_file(self.dir.join(format!("{i}.mp4")));
        }
        let _ = fs::remove_file(self.dir.join("list.txt"));
        if !self.keep {
            let _ = fs::remove_file(self.dir.join("full.mp4"));
            let _ = fs::remove_dir(&self.dir);
        }
    }
}
fn stage(root: &Path, dir: &Path, input: &(String, i64, Vec<u8>), name: &str) -> Checked<()> {
    let path = Path::new(&input.0);
    let rel = if path.is_absolute() {
        path.strip_prefix(root).map_err(|_| IO_ERR)?
    } else {
        path
    };
    let key = rel.to_str().ok_or(IO_ERR)?;
    if key.contains(':') || !rel.components().all(|p| matches!(p, Component::Normal(_))) {
        return Err(IO_ERR.into());
    }
    for (base, file) in [(root, key), (dir, name)] {
        let (size, hash) =
            artifacts::inspect(base, file).map_err(|_| "archive input unreadable")?;
        if size != input.1 || hash != input.2 {
            return Err("archive input integrity mismatch".into());
        }
        if base == root {
            let mut src = fs::File::open(root.join(rel))
                .map_err(|_| IO_ERR)?
                .take(size as u64 + 1);
            let mut dest = fs::File::create_new(dir.join(name)).map_err(|_| IO_ERR)?;
            if io::copy(&mut src, &mut dest).map_err(|_| IO_ERR)? != size as u64 {
                return Err(IO_ERR.into());
            }
        }
    }
    Ok(())
}

pub(super) async fn assemble(
    root: &Path,
    inputs: &[(String, i64, Vec<u8>)],
    output_key: &str,
) -> Checked<()> {
    if inputs.is_empty()
        || inputs.len() > 4096
        || inputs
            .iter()
            .any(|(_, size, h)| *size <= 0 || *size as u64 > LIMIT || h.len() != 32)
        || inputs.iter().map(|i| i.1 as u64).sum::<u64>() > LIMIT
    {
        return Err("invalid archive inputs".into());
    }
    let mut work = Arc::new(Work {
        dir: directory(root, output_key, true)?,
        count: inputs.len(),
        keep: false,
    });
    let dir = &work.dir;
    let mut list = String::new();
    let mut signature = None;
    let mut total = 0.;
    for (i, input) in inputs.iter().enumerate() {
        let name = if inputs.len() == 1 {
            "full.mp4".to_owned()
        } else {
            format!("{i}.mp4")
        };
        let (w, r, item, n) = (work.clone(), root.to_owned(), input.clone(), name.clone());
        spawn_blocking(move || stage(&r, &w.dir, &item, &n))
            .await
            .map_err(|_| IO_ERR)??;
        let (streams, duration) = probe(dir, &name).await?;
        if signature.as_ref().is_some_and(|s| s != &streams) {
            return Err("incompatible archive streams".into());
        }
        signature = Some(streams);
        total += duration;
        // Only generated decimal filenames enter the manifest, even for absolute input keys.
        list.push_str(&format!("file '{name}'\n"));
    }
    if inputs.len() > 1 {
        fs::File::create_new(dir.join("list.txt"))
            .and_then(|mut f| f.write_all(list.as_bytes()))
            .map_err(|_| IO_ERR)?;
        run(
            "ffmpeg",
            Some(dir),
            &[
                "-nostdin",
                "-v",
                "error",
                "-n",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                "concat,mov",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                "list.txt",
                "-map",
                "0",
                "-c",
                "copy",
                "full.mp4",
            ],
            1800,
        )
        .await?;
    }
    let w = work.clone();
    spawn_blocking(move || {
        fs::OpenOptions::new()
            .write(true)
            .open(w.dir.join("full.mp4"))
            .and_then(|f| {
                if !(1..=LIMIT).contains(&f.metadata()?.len()) {
                    return Err(io::ErrorKind::InvalidData.into());
                }
                f.sync_all()
            })
    })
    .await
    .map_err(|_| IO_ERR)?
    .map_err(|_| IO_ERR)?;
    let (actual, duration) = probe(dir, "full.mp4").await?;
    if Some(actual) != signature
        || !total.is_finite()
        || (duration - total).abs() > 0.15 + 0.002 * inputs.len() as f64
    {
        return Err("archive output validation failed".into());
    }
    run(
        "ffmpeg",
        Some(dir),
        &[
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-i",
            "full.mp4",
            "-map",
            "0",
            "-abort_on",
            "empty_output_stream",
            "-f",
            "null",
            "-",
        ],
        7200,
    )
    .await?;
    Arc::get_mut(&mut work).ok_or(IO_ERR)?.keep = true;
    Ok(())
}

pub(super) async fn discard(root: &Path, output_key: &str) {
    if let Ok(dir) = directory(root, output_key, false) {
        let _ = fs::remove_file(dir.join("full.mp4"));
        let _ = fs::remove_dir(dir);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Temp(PathBuf);
    impl Temp {
        fn new() -> Self {
            let path = std::env::temp_dir().join(Uuid::new_v4().to_string());
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }
    impl Drop for Temp {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn key() -> String {
        format!("series-repairs/{}/full.mp4", Uuid::new_v4())
    }
    #[tokio::test]
    async fn rejects_invalid_keys_and_bad_hash_without_leaving_output() {
        let tmp = Temp::new();
        let root = &tmp.0;
        fs::write(root.join("a"), b"x").unwrap();
        assert!(directory(root, "series-repairs/../full.mp4", true).is_err());
        for path in [
            "a".to_owned(),
            "../a".to_owned(),
            root.parent()
                .unwrap()
                .join("a")
                .to_string_lossy()
                .into_owned(),
        ] {
            let output = key();
            assert!(assemble(root, &[(path, 1, vec![0; 32])], &output)
                .await
                .is_err());
            assert!(!root.join(output).parent().unwrap().exists());
        }
    }
    #[tokio::test]
    async fn local_mp4_copy_concat_and_no_overwrite() {
        if matches!(preflight().await,Err(e) if e.ends_with("unavailable")) {
            return;
        }
        let tmp = Temp::new();
        let root = &tmp.0;
        let name = "clip ' one.mp4";
        run(
            "ffmpeg",
            Some(root),
            &[
                "-nostdin",
                "-n",
                "-f",
                "lavfi",
                "-i",
                "color=size=64x64:duration=1",
                "-f",
                "lavfi",
                "-i",
                "sine=duration=1",
                "-c:v",
                "mpeg4",
                "-c:a",
                "aac",
                name,
            ],
            30,
        )
        .await
        .unwrap();
        let (size, hash) = artifacts::inspect(root, name).unwrap();
        let input = (name.to_owned(), size, hash.clone());
        let output = key();
        assemble(root, std::slice::from_ref(&input), &output)
            .await
            .unwrap();
        assert!(assemble(root, std::slice::from_ref(&input), &output)
            .await
            .is_err());
        assert_eq!(
            artifacts::inspect(root, &output).unwrap(),
            (size, hash.clone())
        );
        discard(root, &output).await;
        assert!(!root.join(&output).exists());
        let absolute = root.join(name).to_str().unwrap().to_owned();
        assemble(root, &[input, (absolute, size, hash)], &output)
            .await
            .unwrap();
        let dir = directory(root, &output, false).unwrap();
        assert_eq!(fs::read_dir(&dir).unwrap().count(), 1);
        assert!((probe(&dir, "full.mp4").await.unwrap().1 - 2.).abs() < 0.15);
    }
}
