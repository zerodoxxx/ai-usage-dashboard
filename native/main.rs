use ai_usage_dashboard::{agy, claude, codex, configure, install, server, store, writer};
use std::{env, path::Path, process::ExitCode};

const HELP: &str = "AI Usage Dashboard
  ai-usage-dashboard [--host 127.0.0.1] [--port 8765] [--open | --no-browser]
  ai-usage-dashboard codex-hook | claude-hook | agy-hook [OPTIONS]
  ai-usage-dashboard import-t3 [--t3-state-dir PATH] [--db PATH]
  ai-usage-dashboard configure-aa
  ai-usage-dashboard install-hooks <codex|claude|agy> [OPTIONS]";

fn launch(args: &[String]) -> Result<(), String> {
    match args.first().map(String::as_str) {
        Some("__analytics") => return server::analytics_worker(),
        Some("__setup-check") => return install::setup_check(&args[1..]),
        Some("__setup-db") if args.len() <= 2 => {
            return writer::prepare_setup_database(&store::db_path(), args.get(1).map(Path::new));
        }
        Some("codex-hook") => return codex::run(&args[1..]),
        Some("claude-hook") => return claude::run(&args[1..]),
        Some("agy-hook") => return agy::run(&args[1..]),
        Some("import-t3") => return agy::replay(&args[1..]),
        Some("configure-aa") => return configure::run(&args[1..]),
        Some("install-hooks") => return install::run(args.get(1).ok_or(HELP)?, &args[2..]),
        _ => {}
    }
    let mut host = "127.0.0.1";
    let mut port = 8765;
    let mut open = false;
    let mut it = args.iter();
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--open" => open = true,
            "--no-browser" => open = false,
            "--no-reload" => {}
            "--port" => {
                port = it
                    .next()
                    .ok_or(HELP)?
                    .parse::<u16>()
                    .map_err(|_| "invalid port")?
            }
            "--host" => host = it.next().ok_or(HELP)?,
            "-h" | "--help" => {
                println!("{HELP}");
                return Ok(());
            }
            "-V" | "--version" => {
                println!("ai-usage-dashboard {}", env!("CARGO_PKG_VERSION"));
                return Ok(());
            }
            _ => return Err(format!("Unknown option {arg:?}\n{HELP}")),
        }
    }
    // Hooks never start the server runtime or touch network pricing.
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(4)
        .build()
        .map_err(|e| e.to_string())?
        .block_on(server::run(host, port, open))
}

fn main() -> ExitCode {
    match launch(&env::args().skip(1).collect::<Vec<_>>()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{e}");
            ExitCode::FAILURE
        }
    }
}
