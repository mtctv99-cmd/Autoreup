//! A dedicated pipe thread allows deadlines even if the child stops reading stdin.
use super::{new_session, ort_predict, ResultBox, Session};
use std::{
    io::{Read, Write},
    path::Path,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver, Sender},
    time::{Duration, Instant},
};
const SIZE: usize = 512 * 512;
struct Runner {
    child: Child,
    request: Sender<Vec<u8>>,
    reply: Receiver<std::io::Result<Vec<u8>>>,
}
impl Drop for Runner {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
fn swap_rb(buf: &mut [u8]) {
    for pixel in buf.chunks_exact_mut(3) {
        pixel.swap(0, 2);
    }
}
impl Runner {
    fn start(mut command: Command, timeout: Duration) -> ResultBox<Self> {
        let (request, rx) = mpsc::channel::<Vec<u8>>();
        let (tx, reply) = mpsc::channel();
        let mut runner = Self {
            child: command
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()?,
            request,
            reply,
        };
        let mut reader = runner.child.stdout.take().ok_or("missing fused stdout")?;
        let mut writer = runner.child.stdin.take().ok_or("missing fused stdin")?;
        std::thread::Builder::new().spawn(move || {
            let mut header = vec![0; 8];
            let ready = reader.read_exact(&mut header).map(|_| header);
            if tx.send(ready).is_err() {
                return;
            }
            for input in rx {
                let mut pred = vec![0; SIZE * 3];
                let result = writer
                    .write_all(&input)
                    .and_then(|_| writer.flush())
                    .and_then(|_| reader.read_exact(&mut pred))
                    .map(|_| pred);
                let failed = result.is_err();
                if tx.send(result).is_err() || failed {
                    break;
                }
            }
        })?;
        if runner.reply.recv_timeout(timeout)?? != b"LAMA512\n" {
            return Err("invalid fused handshake".into());
        }
        Ok(runner)
    }
    fn predict(&self, rgb: &[u8], mask: &[u8], timeout: Duration) -> ResultBox<Vec<u8>> {
        if rgb.len() != SIZE * 3 || mask.len() != SIZE {
            return Err("invalid fused input size".into());
        }
        let mut data = Vec::with_capacity(SIZE * 4);
        data.extend_from_slice(rgb);
        swap_rb(&mut data);
        data.extend_from_slice(mask);
        self.request
            .send(data)
            .map_err(|_| "fused process disconnected")?;
        let mut pred = self.reply.recv_timeout(timeout)??;
        swap_rb(&mut pred);
        Ok(pred)
    }
}
pub(super) struct Engine<'a> {
    model: &'a str,
    gpu: bool,
    ort: Option<Session>,
    runner: Option<Runner>,
    pub fused_calls: u64,
    pub fallback: bool,
}
impl<'a> Engine<'a> {
    pub fn new(model: &'a str, gpu: bool, video: bool) -> ResultBox<Self> {
        let mut engine = Self {
            model,
            gpu,
            ort: None,
            runner: None,
            fused_calls: 0,
            fallback: false,
        };
        if gpu && video {
            if let (Some(python), Some(script)) = (
                std::env::var_os("PGRUST_LAMA_PYTHON"),
                std::env::var_os("PGRUST_LAMA_FUSED_RUNNER"),
            ) {
                let launch = || -> ResultBox<Runner> {
                    if !Path::new(&python).is_absolute() || !Path::new(&script).is_absolute() {
                        return Err("absolute Python and runner paths required".into());
                    }
                    let device = std::env::var("PGRUST_LAMA_DEVICE")
                        .unwrap_or_else(|_| "0".into())
                        .parse::<u32>()?;
                    let mut cmd = Command::new(python);
                    cmd.arg(script)
                        .arg("--model")
                        .arg(Path::new(model).canonicalize()?)
                        .arg("--gpu")
                        .arg(device.to_string());
                    Runner::start(cmd, Duration::from_secs(120))
                };
                match launch() {
                    Ok(runner) => engine.runner = Some(runner),
                    Err(err) => {
                        engine.fallback = true;
                        eprintln!("LaMa fused startup failed, using ORT: {err}");
                    }
                }
            }
        }
        if engine.runner.is_none() {
            engine.ort = Some(new_session(model, gpu)?);
        }
        Ok(engine)
    }
    pub fn predict(&mut self, rgb: &[u8], mask: &[u8]) -> ResultBox<(Vec<u8>, f64)> {
        if let Some(runner) = &self.runner {
            let start = Instant::now();
            match runner.predict(rgb, mask, Duration::from_secs(30)) {
                Ok(pred) => {
                    self.fused_calls += 1;
                    return Ok((pred, start.elapsed().as_secs_f64() * 1000.));
                }
                Err(err) => {
                    eprintln!("LaMa fused inference failed, retrying ROI with ORT: {err}");
                    self.fallback = true;
                    // Reap before allocating another GPU session. Never composite short reads.
                    drop(self.runner.take());
                    self.ort = Some(new_session(self.model, self.gpu)?);
                }
            }
        }
        ort_predict(
            self.ort.as_mut().ok_or("missing inference backend")?,
            rgb,
            mask,
        )
    }
    pub fn backend(&self) -> &'static str {
        if self.runner.is_some() {
            "fused"
        } else if self.fused_calls > 0 {
            "fused_then_ort"
        } else {
            "ort"
        }
    }
}
#[cfg(all(test, unix))]
mod tests {
    use super::*;
    fn mock(body: &str) -> Command {
        let mut c = Command::new("python3");
        c.args(["-uc", body]);
        c
    }
    #[test]
    fn persistent_bgr_with_binary_mask() {
        let runner=Runner::start(mock("import sys\nprint('LAMA512')\nfor _ in range(2):\n data=sys.stdin.buffer.read(1048576)\n assert data[:3]==bytes([3,2,1]) and data[-1]==255\n sys.stdout.buffer.write(bytes([6,5,4])*262144)"),Duration::from_secs(3)).unwrap();
        for _ in 0..2 {
            let out = runner
                .predict(
                    &[1, 2, 3].repeat(SIZE),
                    &vec![255; SIZE],
                    Duration::from_secs(3),
                )
                .unwrap();
            assert_eq!(out, [4, 5, 6].repeat(SIZE));
        }
    }
    #[test]
    fn rejects_bad_handshake_short_reply_and_stalls() {
        let deadline = Duration::from_secs(3);
        assert!(Runner::start(mock("print('garbage')"), deadline).is_err());
        assert!(Runner::start(
            mock("import time; time.sleep(60)"),
            Duration::from_millis(100)
        )
        .is_err());
        for body in [
            "import sys; print('LAMA512'); sys.stdin.buffer.read(1048576); print('short')",
            "import time; print('LAMA512'); time.sleep(60)",
        ] {
            let runner = Runner::start(mock(body), deadline).unwrap();
            assert!(runner
                .predict(
                    &vec![0; SIZE * 3],
                    &vec![0; SIZE],
                    Duration::from_millis(500)
                )
                .is_err());
        }
    }
}
