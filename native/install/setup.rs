//! Check every selected installer before setup changes any configuration.
use super::*;
use std::collections::BTreeSet;

fn pins(p: Provider, plan: &HookPlan) -> BTreeSet<PathBuf> {
    let mut databases = BTreeSet::new();
    let hooks = if p == Provider::Agy {
        &plan.existing["agy-token-tracker"]
    } else {
        &plan.existing["hooks"]
    };
    for event in p.events() {
        for group in hooks[*event].as_array().into_iter().flatten() {
            if let Some([_, _, db]) = legacy_group(group, p, event, &plan.publisher) {
                databases.insert(PathBuf::from(db));
                continue;
            }
            let handlers = if p == Provider::Agy {
                std::slice::from_ref(group)
            } else {
                group["hooks"].as_array().map_or(&[][..], Vec::as_slice)
            };
            for handler in handlers {
                if managed(handler, p, &plan.publisher)
                    && let Some(words) = handler["command"].as_str().and_then(shell_words)
                    && let Some(pair) = words.windows(2).find(|pair| pair[0] == "--db")
                {
                    databases.insert(PathBuf::from(&pair[1]));
                }
            }
        }
    }
    databases
}

// The Python installer used Path.resolve() before the first capture, when
// the database and even its parent directory might not have existed yet.
fn resolved(path: &Path) -> PathBuf {
    if !path.is_absolute() {
        return path.to_owned();
    }
    for ancestor in path.ancestors() {
        if let Ok(mut real) = fs::canonicalize(ancestor) {
            if ancestor != path {
                real.push(
                    path.strip_prefix(ancestor)
                        .expect("an ancestor is a prefix"),
                );
            }
            return real;
        }
    }
    path.to_owned()
}

/// Private setup.sh protocol. Only differing database paths go to stdout,
/// never the rest of a user's configuration or any executable shell text.
pub fn setup_check(providers: &[String]) -> Result<(), String> {
    let source = std::env::current_exe().map_err(|e| e.to_string())?;
    let mut databases = BTreeSet::new();
    for name in providers {
        let p = Provider::parse(name)?;
        let opts = options(p, &[])?;
        let plan = plan(p, &opts, &source)?;
        existing_release(&plan.publisher, &plan.hash)?;
        for path in pins(p, &plan) {
            let path = resolved(&path);
            if !path.is_absolute() || path.to_str().is_none_or(|s| s.contains(char::is_control)) {
                return Err(format!(
                    "Review the database path in {}",
                    plan.config.display()
                ));
            }
            databases.insert(path);
        }
    }
    if databases.len() > 1 && std::env::var_os("AI_USAGE_DB_PATH").is_none_or(|v| v.is_empty()) {
        return Err(format!(
            "Selected hooks use different databases: {databases:?}. Select one at a time or set AI_USAGE_DB_PATH. Setup cannot merge databases."
        ));
    }
    let target = resolved(&absolute(crate::store::db_path())?);
    for db in databases {
        if db != target {
            println!("{}", db.display());
        }
    }
    Ok(())
}
