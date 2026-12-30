#![forbid(unsafe_code)]

use std::net::SocketAddr;
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use gap_core::runtime_profile::RuntimeTopology;
use gap_server::CancellationToken;
use gap_transport::ServeOptions;
use tokio::net::TcpListener;
use tracing::{error, info};
use tracing_subscriber::EnvFilter;

use infitrans_gateway::{
    DEFAULT_BACKEND_URL, InfiTransGatewayOptions, build_gateway_from_config_file,
};

fn init_logging() {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    let log_json = std::env::var("GAP_TELEMETRY__LOG_JSON")
        .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
        .unwrap_or(false);
    if log_json {
        let _ = tracing_subscriber::fmt()
            .json()
            .with_env_filter(filter)
            .with_writer(std::io::stderr)
            .try_init();
    } else {
        let _ = tracing_subscriber::fmt()
            .with_env_filter(filter)
            .with_writer(std::io::stderr)
            .try_init();
    }
}

fn has_flag(name: &str) -> bool {
    std::env::args().skip(1).any(|a| a == name)
}

fn parse_config_path() -> PathBuf {
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--config" || arg == "-c" {
            if let Some(p) = args.next() {
                return PathBuf::from(p);
            }
        } else if let Some(rest) = arg.strip_prefix("--config=") {
            return PathBuf::from(rest);
        }
    }
    if let Ok(env_path) = std::env::var("GAP_CONFIG")
        && !env_path.trim().is_empty()
    {
        return PathBuf::from(env_path);
    }
    PathBuf::from("../../gap/gap.toml")
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        () = ctrl_c => {}
        () = terminate => {}
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    init_logging();

    let config_path = parse_config_path();
    let backend_url = std::env::var("INFITRANS_BACKEND_URL")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| DEFAULT_BACKEND_URL.to_owned());
    let frontend_dir = std::env::var("FRONTEND_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from);
    let local_ipc_socket = std::env::var("GAP_LOCAL_IPC_SOCKET")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from);
    let local_ipc_named_pipe = std::env::var("GAP_LOCAL_IPC_NAMED_PIPE")
        .ok()
        .filter(|s| !s.trim().is_empty());
    let enable_inproc_branch = has_flag("--enable-inproc-branch")
        || std::env::var("INFITRANS_INPROC_BRANCH")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
    let inproc_branch_id = std::env::var("INFITRANS_INPROC_BRANCH_ID")
        .ok()
        .filter(|s| !s.trim().is_empty());
    let listen_override = std::env::var("GAP_LISTEN")
        .ok()
        .filter(|s| !s.trim().is_empty());

    let runtime = match build_gateway_from_config_file(
        &config_path,
        InfiTransGatewayOptions {
            backend_url: Some(backend_url.clone()),
            frontend_dir: frontend_dir.clone(),
            local_ipc_socket: local_ipc_socket.clone(),
            local_ipc_named_pipe: local_ipc_named_pipe.clone(),
            enable_inproc_branch,
            inproc_branch_id: inproc_branch_id.clone(),
            ..Default::default()
        },
    )
    .await
    {
        Ok(res) => res,
        Err(err) => {
            error!(config = %config_path.display(), error = %err, "failed to assemble embedded InfiTrans GAP v2.2.0 gateway");
            return ExitCode::FAILURE;
        }
    };

    let listen_str = listen_override.unwrap_or_else(|| runtime.config.server.listen.clone());
    let addr: SocketAddr = match listen_str.parse() {
        Ok(a) => a,
        Err(err) => {
            error!(listen = %listen_str, error = %err, "invalid listen socket address");
            return ExitCode::FAILURE;
        }
    };

    let serve_opts = ServeOptions {
        shutdown_grace: Duration::from_millis(runtime.config.server.shutdown_grace_ms),
        tcp_nodelay: runtime.config.server.runtime.tcp_nodelay,
        listen_backlog: i32::try_from(runtime.config.server.runtime.listen_backlog)
            .unwrap_or(1024)
            .max(1),
        ..Default::default()
    };

    let snapshot_cache_from_cache = runtime.gateway.snapshot_cache_status().from_cache;
    let active_modes = runtime.gateway.transport_controller().active_modes();
    let ipc_active = active_modes.local_ipc.enabled;
    let offline_lan_active = active_modes.offline_lan.enabled;
    let runtime_cfg = &runtime.config.server.runtime;
    let fast_path_cfg = &runtime.config.gateway.fast_path;
    let hw_profile = runtime.hardware_profile();
    let engine_cfg = runtime.engine_config();

    let serve_res = match runtime_cfg.topology {
        RuntimeTopology::WorkStealing => {
            let listener = match TcpListener::bind(addr).await {
                Ok(l) => l,
                Err(err) => {
                    error!(addr = %addr, error = %err, "failed to bind gateway TCP listener");
                    return ExitCode::FAILURE;
                }
            };
            let bound_addr = listener.local_addr().unwrap_or(addr);
            info!(
                listen = %bound_addr,
                backend_url = %backend_url,
                frontend_dir = ?frontend_dir,
                topology = "work_stealing",
                shards = 1usize,
                wait_strategy = ?runtime_cfg.wait_strategy,
                operation_cache = fast_path_cfg.operation_cache_enabled,
                pre_parse_response_cache = fast_path_cfg.pre_parse_response_cache,
                simd_tier = ?hw_profile.simd_tier,
                logical_cores = hw_profile.logical_cores,
                cache_line_bytes = hw_profile.cache_line_bytes,
                recommended_hot_shards = hw_profile.recommended_hot_shards,
                recommended_bg_threads = hw_profile.recommended_bg_threads,
                bloom_semi_join = engine_cfg.bloom_semi_join,
                idempotency_shield = engine_cfg.idempotency_shield,
                quantized_vector_mode = ?engine_cfg.quantized_vector_mode,
                redactor_automaton = engine_cfg.redactor_automaton,
                cedar_bitset_eval = engine_cfg.cedar_bitset_eval,
                slot_pool_ring = engine_cfg.slot_pool_ring,
                local_ipc = ipc_active,
                offline_lan = offline_lan_active,
                local_ipc_socket = ?local_ipc_socket,
                snapshot_cache_from_cache,
                "InfiTrans embedded GAP v2.2.0 gateway listening (Milestone M22+M23, Strict Zero-MCP)"
            );
            gap_transport::serve(listener, runtime.router, shutdown_signal(), serve_opts).await
        }
        RuntimeTopology::ThreadPerCore => {
            let shards = runtime_cfg.effective_shards().max(1);
            let cancel = CancellationToken::new();
            let router_template = runtime.router.clone();
            let (bound_addr, handle) = match gap_transport::serve_thread_per_core(
                addr,
                shards,
                move || router_template.clone(),
                cancel.clone(),
                serve_opts,
                None,
            ) {
                Ok(res) => res,
                Err(err) => {
                    error!(addr = %addr, shards, error = %err, "failed to bind ThreadPerCore SO_REUSEPORT gateway shards");
                    return ExitCode::FAILURE;
                }
            };
            info!(
                listen = %bound_addr,
                backend_url = %backend_url,
                frontend_dir = ?frontend_dir,
                topology = "thread_per_core",
                shards,
                wait_strategy = ?runtime_cfg.wait_strategy,
                operation_cache = fast_path_cfg.operation_cache_enabled,
                pre_parse_response_cache = fast_path_cfg.pre_parse_response_cache,
                simd_tier = ?hw_profile.simd_tier,
                logical_cores = hw_profile.logical_cores,
                cache_line_bytes = hw_profile.cache_line_bytes,
                recommended_hot_shards = hw_profile.recommended_hot_shards,
                recommended_bg_threads = hw_profile.recommended_bg_threads,
                bloom_semi_join = engine_cfg.bloom_semi_join,
                idempotency_shield = engine_cfg.idempotency_shield,
                quantized_vector_mode = ?engine_cfg.quantized_vector_mode,
                redactor_automaton = engine_cfg.redactor_automaton,
                cedar_bitset_eval = engine_cfg.cedar_bitset_eval,
                slot_pool_ring = engine_cfg.slot_pool_ring,
                local_ipc = ipc_active,
                offline_lan = offline_lan_active,
                local_ipc_socket = ?local_ipc_socket,
                snapshot_cache_from_cache,
                "InfiTrans embedded GAP v2.2.0 gateway listening (Milestone M22+M23, Strict Zero-MCP)"
            );
            let mut join_fut = Box::pin(handle.join_async());
            tokio::select! {
                () = shutdown_signal() => {
                    cancel.cancel();
                    join_fut.await
                }
                res = &mut join_fut => res,
            }
        }
    };

    let mut modes = runtime.gateway.transport_controller().active_modes();
    if modes.local_ipc.enabled || modes.offline_lan.enabled {
        modes.local_ipc.enabled = false;
        modes.offline_lan.enabled = false;
        let _ = runtime.gateway.set_transport_modes(modes).await;
    }

    if let Err(err) = serve_res {
        error!(error = %err, "embedded gateway server exited with error");
        return ExitCode::FAILURE;
    }

    ExitCode::SUCCESS
}
