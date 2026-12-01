mod runner;
#[cfg(windows)]
mod windows;

use std::{
    env,
    error::Error,
    io,
    net::{Ipv4Addr, SocketAddr},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::Instant,
};

use axum::{Json as HttpJson, Router, routing::get};
use futures_util::future::join_all;
use rmcp::{
    ErrorData, Json, ServerHandler,
    handler::server::{router::tool::ToolRouter, wrapper::Parameters},
    model::{Implementation, ServerCapabilities, ServerConfig},
    tool, tool_handler, tool_router,
    transport::{
        StreamableHttpService,
        streamable_http_server::{StreamableHttpServerConfig, session::local::LocalSessionManager},
    },
};
use runner::{Batch, BatchResult, Runner};
use serde_json::json;
use tokio::{net::TcpListener, sync::Semaphore};
use tracing::{error, info};

#[derive(Clone)]
struct PythonServer {
    runner: Runner,
    next_call: Arc<AtomicU64>,
    tool_router: ToolRouter<Self>,
}

#[tool_router]
impl PythonServer {
    #[tool(
        description = "Run Python code directly from the code field, or run an existing .py file from the script field. Provide exactly one per job and set its absolute working directory. Submit independent jobs together. Results are returned in input order."
    )]
    async fn run_python(
        &self,
        Parameters(batch): Parameters<Batch>,
    ) -> Result<Json<BatchResult>, ErrorData> {
        batch
            .validate()
            .map_err(|message| ErrorData::invalid_params(message, None))?;
        let call_id = self.next_call.fetch_add(1, Ordering::Relaxed);
        let queued = Instant::now();
        info!(call_id, jobs = batch.jobs.len(), "batch received");
        let runner = self.runner.clone();
        // Keep accepted work and its semaphore permits owned even if the HTTP client disconnects.
        let results = tokio::spawn(async move {
            let results = join_all(
                batch
                    .jobs
                    .into_iter()
                    .map(|job| runner.run(call_id, queued, job)),
            )
            .await;
            info!(call_id, jobs = results.len(), "batch completed");
            BatchResult { results }
        })
        .await
        .map_err(|err| {
            error!(call_id, %err, "batch task failed");
            ErrorData::internal_error("batch task failed", None)
        })?;
        Ok(Json(results))
    }
}

#[tool_handler(router = self.tool_router)]
impl ServerHandler for PythonServer {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build()).with_server_info(
            Implementation::new(env!("CARGO_PKG_NAME"), env!("CARGO_PKG_VERSION")),
        )
    }
}

fn config_error(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}

fn env_or(name: &str, default: &str) -> io::Result<String> {
    match env::var(name) {
        Ok(value) => Ok(value),
        Err(env::VarError::NotPresent) => Ok(default.to_owned()),
        Err(err) => Err(config_error(&format!("{name}: {err}"))),
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    tracing_subscriber::fmt()
        .with_ansi(false)
        .with_writer(io::stderr)
        .init();
    let slots = env_or("PYTHON_MCP_SLOTS", "8")?
        .parse::<usize>()
        .ok()
        .filter(|value| (1..=Semaphore::MAX_PERMITS).contains(value))
        .ok_or_else(|| {
            config_error(
                "PYTHON_MCP_SLOTS must be a positive integer within Tokio's semaphore limit",
            )
        })?;
    let port = env_or("PYTHON_MCP_PORT", "0")?
        .parse::<u16>()
        .map_err(|_| config_error("PYTHON_MCP_PORT must be an integer between 0 and 65535"))?;
    let executable = env::var_os("PYTHON_MCP_EXECUTABLE")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute() && Path::is_file(path))
        .ok_or_else(|| {
            config_error(
                "PYTHON_MCP_EXECUTABLE must point to an existing absolute interpreter path",
            )
        })?;

    let listener = TcpListener::bind(SocketAddr::from((Ipv4Addr::LOCALHOST, port))).await?;
    let pid = std::process::id();
    let server = PythonServer {
        runner: Runner::new(executable, slots),
        next_call: Arc::new(AtomicU64::new(1)),
        tool_router: PythonServer::tool_router(),
    };
    let config = StreamableHttpServerConfig::default()
        .with_legacy_session_mode(false)
        .with_json_response(true)
        .enforce_origin_validation();
    let mcp: StreamableHttpService<PythonServer, LocalSessionManager> =
        StreamableHttpService::new(move || Ok(server.clone()), Default::default(), config);
    let app =
        Router::new()
            .route(
                "/health",
                get(move || async move {
                    HttpJson(json!({ "status": "ok", "pid": pid, "slots": slots }))
                }),
            )
            .route_service("/mcp", mcp);
    info!(address = %listener.local_addr()?, pid, slots, "listening");
    axum::serve(listener, app).await?;
    Ok(())
}
