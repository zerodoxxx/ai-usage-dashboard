//! Native local usage dashboard. Public HTTP compatibility lives in `server`.
pub mod aa;
pub mod aggregate;
pub mod agy;
mod cache;
pub mod capability;
pub mod claude;
pub mod codex;
pub mod compare;
#[cfg(unix)]
pub mod configure;
#[cfg(not(unix))]
pub mod configure {
    /// Private key storage requires filesystem permission support.
    pub fn run(_args: &[String]) -> Result<(), String> {
        Err("Artificial Analysis key configuration is unsupported on this platform".into())
    }
}
pub mod groups;
pub mod install;
pub mod period;
pub mod pricing;
pub mod routing;
pub mod server;
pub mod store;
pub mod types;
mod views;
mod worker;
pub mod writer;
