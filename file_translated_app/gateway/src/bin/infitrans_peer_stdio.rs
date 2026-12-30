#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

//! Standalone serverless `stdio://` (`FED-021`) and pure-CLI (`CMP-060`) binary for InfiTrans.
//!
//! Links solely to OS system libraries so macOS Seatbelt (`sandbox-exec -p`) and Linux `bwrap`
//! execute it natively with zero virtualenv or external runtime dependencies.
//!
//! Modes:
//! - Default / `serve` / `serve-stdio` (`[--prefix <name>]`): serves `gap.ngc.v1` NDJSON-RPC 2.0
//!   over `stdin`/`stdout` (zero non-protocol bytes written to `stdout`).
//! - `cli <subcommand> [...]`: executes a single deterministic command and emits compact JSON
//!   on `stdout` for `gap-ngc-cli` (`protocol = "cli"`).

use std::process::ExitCode;
use std::sync::Arc;

use gap_ngc_sdk::core::{ServerConfig, ServerCore};
use gap_ngc_sdk::stdio::serve_stdio;
use infitrans_gateway::inproc_connector::{
    InfiTransInprocConnector, collect_model_routes_from_env, run_cli_subcommand,
};

#[tokio::main]
async fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();

    if let Some((first, rest)) = args.split_first()
        && first == "cli"
    {
        let (routes, default_model) = collect_model_routes_from_env(std::env::vars());
        return match run_cli_subcommand(rest, &routes, &default_model) {
            Ok(val) => {
                println!("{val}");
                ExitCode::SUCCESS
            }
            Err(msg) => {
                eprintln!("{msg}");
                ExitCode::from(2)
            }
        };
    }

    let mut prefix = "stdio".to_owned();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "serve" | "serve-stdio" => {}
            "--prefix" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("missing value for --prefix");
                    return ExitCode::from(2);
                };
                prefix.clone_from(val);
            }
            other => {
                eprintln!("unknown argument `{other}`");
                return ExitCode::from(2);
            }
        }
        i += 1;
    }

    let connector = match InfiTransInprocConnector::from_env_iter(&prefix, "stdio", std::env::vars())
    {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("{msg}");
            return ExitCode::from(2);
        }
    };

    let core = Arc::new(ServerCore::new(connector, ServerConfig::default()));
    let stdin = tokio::io::BufReader::new(tokio::io::stdin());
    let stdout = tokio::io::stdout();
    if let Err(err) = serve_stdio(core, stdin, stdout).await {
        eprintln!("infitrans-peer-stdio exited with I/O error: {err}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
