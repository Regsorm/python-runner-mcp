use std::{
    io,
    path::{Component, PathBuf},
    process::Stdio,
    sync::Arc,
    time::{Duration, Instant},
};

use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    sync::Semaphore,
    time::timeout_at,
};
use tracing::{error, info};

const OUTPUT_LIMIT: usize = 64 * 1024;
const TIMEOUT_DEFAULT_MS: u64 = 30_000;

fn default_timeout_ms() -> u64 {
    TIMEOUT_DEFAULT_MS
}

#[derive(Deserialize, JsonSchema)]
pub struct Batch {
    #[schemars(length(min = 1))]
    pub jobs: Vec<Job>,
}

#[derive(Deserialize, JsonSchema)]
#[schemars(extend("oneOf" = [
    {"required": ["script"], "properties": {"script": {"type": "string"}}},
    {"required": ["code"], "properties": {"code": {"type": "string"}}}
]))]
pub struct Job {
    #[schemars(length(min = 1))]
    id: String,
    /// Path to an existing .py file, relative to cwd or absolute. Provide script or code.
    script: Option<PathBuf>,
    /// Python source for a one-off task. The interpreter reads it from stdin.
    code: Option<String>,
    #[serde(default)]
    args: Vec<String>,
    /// Absolute working directory on the server.
    cwd: PathBuf,
    #[serde(default = "default_timeout_ms")]
    #[schemars(range(min = 1))]
    timeout_ms: u64,
}

impl Batch {
    pub fn validate(&self) -> Result<(), String> {
        if self.jobs.is_empty() {
            return Err("jobs must contain at least one job".into());
        }
        let mut seen = std::collections::HashSet::new();
        for (index, job) in self.jobs.iter().enumerate() {
            let requirement = if job.id.trim().is_empty() || !seen.insert(&job.id) {
                "id must be nonempty and unique"
            } else if !job.cwd.is_absolute() {
                "cwd must be absolute"
            } else if job.timeout_ms == 0 {
                "timeout_ms must be positive"
            } else if let Err(message) = job.validate_source() {
                message
            } else {
                continue;
            };
            return Err(format!("jobs[{index}]: {requirement}"));
        }
        Ok(())
    }
}

impl Job {
    fn validate_source(&self) -> Result<(), &'static str> {
        match (&self.script, &self.code) {
            (Some(script), None) => {
                if !script
                    .extension()
                    .is_some_and(|ext| ext.eq_ignore_ascii_case("py"))
                {
                    return Err("script must have a .py extension");
                }
                if !script.is_absolute()
                    && (script.has_root()
                        || matches!(script.components().next(), Some(Component::Prefix(_))))
                {
                    return Err("script must be fully absolute or relative to cwd");
                }
                Ok(())
            }
            (None, Some(code)) if !code.trim().is_empty() => Ok(()),
            (None, Some(_)) => Err("code must be nonempty"),
            _ => Err("provide exactly one of script or code"),
        }
    }
}

#[derive(Serialize, JsonSchema)]
pub struct BatchResult {
    pub results: Vec<JobResult>,
}

#[derive(Debug, Serialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
enum Status {
    Ok,
    ExitError,
    SpawnError,
    Timeout,
}

#[derive(Serialize, JsonSchema)]
pub struct JobResult {
    id: String,
    status: Status,
    #[serde(skip_serializing_if = "Option::is_none")]
    exit_code: Option<i32>,
    stdout: String,
    stderr: String,
    queue_ms: u64,
    run_ms: u64,
}

#[derive(Clone)]
pub struct Runner {
    executable: Arc<PathBuf>,
    slots: Arc<Semaphore>,
}

impl Runner {
    pub fn new(executable: PathBuf, slots: usize) -> Self {
        Self {
            executable: Arc::new(executable),
            slots: Arc::new(Semaphore::new(slots)),
        }
    }

    pub async fn run(&self, call_id: u64, queued: Instant, job: Job) -> JobResult {
        let _permit = self
            .slots
            .acquire()
            .await
            .expect("runner semaphore is never closed");
        let started = tokio::time::Instant::now();
        let queue_ms = millis(queued.elapsed());
        let (status, exit_code, stdout, stderr) = match self.execute(call_id, started, &job).await {
            Ok(outcome) => outcome,
            Err(err) => {
                error!(call_id, job_id = %job.id, %err, "could not start or supervise job");
                (Status::SpawnError, None, String::new(), err.to_string())
            }
        };
        let run_ms = millis(started.elapsed());
        info!(call_id, job_id = %job.id, ?status, ?exit_code, queue_ms, run_ms, "job completed");
        JobResult {
            id: job.id,
            status,
            exit_code,
            stdout,
            stderr,
            queue_ms,
            run_ms,
        }
    }

    async fn execute(
        &self,
        call_id: u64,
        started: tokio::time::Instant,
        job: &Job,
    ) -> io::Result<(Status, Option<i32>, String, String)> {
        let mut command = Command::new(self.executable.as_path());
        if let Some(script) = &job.script {
            command.arg(job.cwd.join(script)).stdin(Stdio::null());
        } else {
            command.arg("-").stdin(Stdio::piped());
        }
        command
            .current_dir(&job.cwd)
            .args(&job.args)
            .env("PYTHONIOENCODING", "utf-8")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        #[cfg(windows)]
        let process_job = crate::windows::ProcessJob::new(&mut command)?;
        let mut child = command.spawn()?;
        #[cfg(windows)]
        if let Err(err) = process_job.attach(&child) {
            terminate(&mut child, call_id, &job.id).await;
            return Err(err);
        }
        info!(call_id, job_id = %job.id, pid = child.id(), "job started");

        let stdin = child.stdin.take();
        let send_code = async move {
            if let (Some(mut stdin), Some(code)) = (stdin, &job.code) {
                // EOF tells Python to execute the source. If it exits early, use its exit code.
                match stdin.write_all(code.as_bytes()).await {
                    Err(err) if err.kind() != io::ErrorKind::BrokenPipe => return Err(err),
                    _ => {}
                }
            }
            Ok(())
        };
        let mut stdout = child.stdout.take().expect("stdout is piped");
        let mut stderr = child.stderr.take().expect("stderr is piped");
        let mut stdout_capture = Capture::default();
        let mut stderr_capture = Capture::default();
        let wait_and_read = async {
            tokio::try_join!(
                child.wait(),
                send_code,
                stdout_capture.drain(&mut stdout),
                stderr_capture.drain(&mut stderr),
            )
        };
        let deadline = started.checked_add(Duration::from_millis(job.timeout_ms));
        let outcome = match deadline {
            Some(deadline) => timeout_at(deadline, wait_and_read).await.ok(),
            None => Some(wait_and_read.await),
        };
        let (status, exit_code) = match outcome {
            Some(Ok((exit, (), (), ()))) => (
                if exit.success() {
                    Status::Ok
                } else {
                    Status::ExitError
                },
                exit.code(),
            ),
            Some(Err(err)) => {
                #[cfg(windows)]
                drop(process_job);
                terminate(&mut child, call_id, &job.id).await;
                return Err(err);
            }
            None => {
                #[cfg(windows)]
                drop(process_job);
                terminate(&mut child, call_id, &job.id).await;
                // Read the remaining buffered bytes after termination. A surviving pipe owner
                // must not be able to keep the slot indefinitely.
                let _ = tokio::time::timeout(Duration::from_secs(1), async {
                    tokio::join!(
                        stdout_capture.drain(&mut stdout),
                        stderr_capture.drain(&mut stderr)
                    )
                })
                .await;
                (Status::Timeout, None)
            }
        };
        Ok((
            status,
            exit_code,
            stdout_capture.finish(),
            stderr_capture.finish(),
        ))
    }
}

async fn terminate(child: &mut Child, call_id: u64, job_id: &str) {
    if let Err(err) = child.start_kill() {
        error!(call_id, job_id, %err, "could not send termination to child");
    }
    if let Err(err) = child.wait().await {
        error!(call_id, job_id, %err, "could not wait for child termination");
    }
}

#[derive(Default)]
struct Capture {
    bytes: Vec<u8>,
    truncated: bool,
}

impl Capture {
    async fn drain(&mut self, reader: &mut (impl AsyncRead + Unpin)) -> io::Result<()> {
        let mut buffer = [0; 8192];
        loop {
            let count = reader.read(&mut buffer).await?;
            if count == 0 {
                return Ok(());
            }
            let keep = count.min(OUTPUT_LIMIT - self.bytes.len());
            self.bytes.extend_from_slice(&buffer[..keep]);
            self.truncated |= keep < count;
        }
    }

    fn finish(self) -> String {
        let mut output = String::from_utf8_lossy(&self.bytes).into_owned();
        if self.truncated {
            output.push_str("\n[output truncated after 65536 bytes]\n");
        }
        output
    }
}

fn millis(duration: Duration) -> u64 {
    u64::try_from(duration.as_millis()).unwrap_or(u64::MAX)
}
