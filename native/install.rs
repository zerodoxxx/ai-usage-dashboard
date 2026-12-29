use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

use chrono::Utc;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);
mod launcher;
mod setup;
pub use setup::setup_check;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Provider {
    Codex,
    Claude,
    Agy,
}

impl Provider {
    fn parse(s: &str) -> Result<Self, String> {
        match s {
            "codex" => Ok(Self::Codex),
            "claude" | "claude-code" => Ok(Self::Claude),
            "agy" | "antigravity" => Ok(Self::Agy),
            _ => Err(format!("Unknown hook provider {s:?}")),
        }
    }
    fn subcommand(self) -> &'static str {
        match self {
            Self::Codex => "codex-hook",
            Self::Claude => "claude-hook",
            Self::Agy => "agy-hook",
        }
    }
    fn events(self) -> &'static [&'static str] {
        match self {
            Self::Codex => &["Stop", "SubagentStop", "Interrupt", "SessionEnd"],
            Self::Claude => &["Stop", "SubagentStop", "SessionEnd"],
            Self::Agy => &["PostInvocation", "Stop"],
        }
    }
    fn legacy(self) -> &'static str {
        match self {
            Self::Codex => "codex_usage_writer.py",
            Self::Claude => "claude_usage_writer.py",
            Self::Agy => "agy_usage_writer.py",
        }
    }
    fn config(self, home: &Path) -> PathBuf {
        match self {
            Self::Codex => home.join("hooks.json"),
            Self::Claude => home.join("settings.json"),
            Self::Agy => home.join("config/hooks.json"),
        }
    }
    fn home_flag(self) -> &'static str {
        match self {
            Self::Codex => "--codex-home",
            Self::Claude => "--claude-home",
            Self::Agy => "--gemini-home",
        }
    }
    fn default_home(self) -> PathBuf {
        let host = std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("."));
        match self {
            Self::Codex => std::env::var_os("CODEX_HOME")
                .filter(|value| !value.is_empty())
                .map(PathBuf::from)
                .unwrap_or_else(|| host.join(".codex")),
            Self::Claude => std::env::var_os("CLAUDE_CONFIG_DIR")
                .filter(|value| !value.is_empty())
                .or_else(|| std::env::var_os("CLAUDE_DIR").filter(|value| !value.is_empty()))
                .map(PathBuf::from)
                .unwrap_or_else(|| host.join(".claude")),
            Self::Agy => std::env::var_os("GEMINI_HOME")
                .filter(|value| !value.is_empty())
                .map(PathBuf::from)
                .unwrap_or_else(|| host.join(".gemini")),
        }
    }
}

#[derive(Debug)]
struct Options {
    home: PathBuf,
    database: PathBuf,
    dry_run: bool,
    uninstall: bool,
}

fn absolute(p: PathBuf) -> Result<PathBuf, String> {
    let p = if p == Path::new("~") {
        std::env::var_os("HOME")
            .map(PathBuf::from)
            .ok_or("HOME is not set")?
    } else if let Some(t) = p.to_str().and_then(|s| s.strip_prefix("~/")) {
        PathBuf::from(std::env::var_os("HOME").ok_or("HOME is not set")?).join(t)
    } else {
        p
    };
    let p = if p.is_absolute() {
        p
    } else {
        std::env::current_dir().map_err(|e| e.to_string())?.join(p)
    };
    // Normalise dot components without following the final symlink.
    let mut result = PathBuf::new();
    for c in p.components() {
        match c {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                result.pop();
            }
            other => result.push(other.as_os_str()),
        }
    }
    Ok(result)
}

fn options(provider: Provider, args: &[String]) -> Result<Options, String> {
    let default_db = crate::store::db_path();
    let mut result = Options {
        home: provider.default_home(),
        database: default_db,
        dry_run: false,
        uninstall: false,
    };
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--dry-run" => result.dry_run = true,
            "--uninstall" => result.uninstall = true,
            flag if flag == provider.home_flag() || flag == "--db" => {
                i += 1;
                let value = args
                    .get(i)
                    .ok_or_else(|| format!("Missing value for {flag}"))?;
                if value.is_empty() {
                    return Err(format!("Empty value for {flag}"));
                }
                if flag == "--db" {
                    result.database = PathBuf::from(value);
                } else {
                    result.home = PathBuf::from(value);
                }
            }
            flag => return Err(format!("Unknown option {flag:?}")),
        }
        i += 1;
    }
    result.home = absolute(result.home)?;
    result.database = absolute(result.database)?;
    Ok(result)
}

fn read_document(path: &Path) -> Result<(Value, Option<Vec<u8>>), String> {
    match fs::symlink_metadata(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok((json!({}), None)),
        Err(e) => Err(format!("Cannot inspect {}: {e}", path.display())),
        Ok(meta) if !meta.file_type().is_file() => Err(format!(
            "Refusing non-regular configuration file {}",
            path.display()
        )),
        Ok(_) => {
            let raw = fs::read(path).map_err(|e| format!("Cannot read {}: {e}", path.display()))?;
            let data: Value = serde_json::from_slice(&raw)
                .map_err(|e| format!("Invalid configuration {}: {e}", path.display()))?;
            if !data.is_object() {
                return Err(format!(
                    "Configuration must be an object: {}",
                    path.display()
                ));
            }
            Ok((data, Some(raw)))
        }
    }
}

fn shell_quote(s: &str) -> String {
    if !s.is_empty()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_@%+=:,./-".contains(&b))
    {
        return s.to_owned();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

fn shell_words(s: &str) -> Option<Vec<String>> {
    shell_words_with_roots(s, &[])
}

// Only the check for possible launcher consumers supplies path aliases.
// Hook ownership always requires the literal command written by the installer.
fn shell_words_with_roots(s: &str, roots: &[(&str, &str)]) -> Option<Vec<String>> {
    let mut out = Vec::new();
    let mut part = String::new();
    let mut state = 0;
    let mut active = false;
    let mut iter = s.chars();
    while !iter.as_str().is_empty() {
        let rest = iter.as_str();
        let c = iter.next()?;
        if part.is_empty()
            && (c == '$' && state != 1 || c == '~' && !active)
            && let Some((tail, root)) = roots.iter().find_map(|(alias, root)| {
                let tail = rest.strip_prefix(alias)?;
                (tail.starts_with('/') || state == 2 && tail.starts_with('"'))
                    .then_some((tail, root))
            })
        {
            part.push_str(root);
            active = true;
            iter = tail.chars();
            continue;
        }
        match state {
            0 => match c {
                '\'' => {
                    state = 1;
                    active = true
                }
                '"' => {
                    state = 2;
                    active = true
                }
                '\\' => {
                    part.push(iter.next()?);
                    active = true
                }
                '\n' | '\r' => return None,
                c if c.is_whitespace() => {
                    if active {
                        out.push(std::mem::take(&mut part));
                        active = false
                    }
                }
                ';' | '|' | '&' | '<' | '>' | '\x60' | '$' => return None,
                _ => {
                    part.push(c);
                    active = true
                }
            },
            1 => {
                if c == '\'' {
                    state = 0
                } else {
                    part.push(c)
                }
            }
            2 => match c {
                '"' => state = 0,
                '\\' => part.push(iter.next()?),
                '\x60' | '$' => return None,
                _ => part.push(c),
            },
            _ => unreachable!(),
        }
    }
    if state != 0 {
        return None;
    }
    if active {
        out.push(part)
    }
    Some(out)
}

fn valid_legacy_args(provider: Provider, args: &[String]) -> bool {
    let value = |arg: &str| !arg.is_empty() && !arg.starts_with('-');
    match (provider, args) {
        (Provider::Codex, [flag, path, deadline, seconds]) => {
            flag == "--db"
                && value(path)
                && deadline == "--deadline-seconds"
                && seconds
                    .parse::<f64>()
                    .is_ok_and(|n| n.is_finite() && n > 0.0)
        }
        (Provider::Agy, [flag, path, home, dir]) => {
            flag == "--db" && value(path) && home == "--gemini-home" && value(dir)
        }
        // Hand-installed hooks with a Python-named interpreter also used
        // abbreviated commands. Custom aliases require the full signature.
        (_, []) => true,
        (_, [flag, path]) => flag == "--db" && value(path),
        _ => false,
    }
}

// Legacy installers resolved the provider home before writing hook paths. A
// later invocation may use a symlink to that same home.
fn publisher_relative_path(install: &Path, path: &Path) -> Option<PathBuf> {
    if !path.is_absolute()
        || path
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        return None;
    }
    if let Ok(relative) = path.strip_prefix(install) {
        return Some(relative.to_path_buf());
    }
    let parent = fs::canonicalize(path.parent()?).ok()?;
    let install = fs::canonicalize(install).ok()?;
    Some(parent.strip_prefix(install).ok()?.join(path.file_name()?))
}

fn pinned_legacy_digest_matches(install: &Path, script: &Path, digest: &str) -> bool {
    if digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit()) {
        return false;
    }
    let Some(relative) = publisher_relative_path(install, script) else {
        return false;
    };
    if relative == Path::new("launch.py") {
        return fs::read_link(install.join("current"))
            .is_ok_and(|path| path == Path::new("releases").join(digest));
    }
    {
        let parts: Vec<_> = relative.components().collect();
        parts.len() == 4
            && parts[0].as_os_str() == "releases"
            && parts[1].as_os_str() == digest
            && parts[2].as_os_str() == "scripts"
    }
}

// Both the legacy Python launcher and the stable native command use the
// same database and deadline arguments. Leave ambiguous commands alone.
fn publisher_matches(
    handler: &Value,
    p: Provider,
    install: &Path,
    script: &Path,
    args: &[String],
) -> bool {
    if handler.get("type").and_then(Value::as_str) != Some("command") {
        return false;
    }
    let path_ok = publisher_relative_path(install, script).is_some_and(|path| {
        if p == Provider::Codex && path == Path::new("launch.py") {
            return true;
        }
        let parts: Vec<_> = path.components().collect();
        parts.len() == 4
            && parts[0].as_os_str() == "releases"
            && parts[1]
                .as_os_str()
                .to_str()
                .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
            && parts[2].as_os_str() == "scripts"
            && parts[3].as_os_str() == p.legacy()
    });
    if !path_ok {
        return false;
    }
    let absolute_arg = |s: &str| {
        let path = Path::new(s);
        path.is_absolute()
            && !path
                .components()
                .any(|part| matches!(part, std::path::Component::ParentDir))
    };
    let optional = |key: &str, expected: Value| handler.get(key).is_none_or(|v| *v == expected);
    match (p, args) {
        (Provider::Codex, [flag, db, deadline_flag, deadline]) => {
            let timeout = match deadline.as_str() {
                "25" | "25.0" => 30,
                "2.5" => 3,
                _ => return false,
            };
            flag == "--db"
                && absolute_arg(db)
                && deadline_flag == "--deadline-seconds"
                && optional("timeout", json!(timeout))
                && optional("async", json!(false))
        }
        (Provider::Claude, [flag, db]) => {
            flag == "--db"
                && absolute_arg(db)
                && optional("timeout", json!(30))
                && optional("async", json!(true))
        }
        (Provider::Agy, [flag, db, home_flag, home]) => {
            flag == "--db"
                && absolute_arg(db)
                && home_flag == "--gemini-home"
                && absolute_arg(home)
                && install.parent().is_some_and(|root| {
                    Path::new(home) == root
                        || fs::canonicalize(home)
                            .is_ok_and(|real| fs::canonicalize(root).is_ok_and(|p| real == p))
                })
                && handler.get("timeout").is_none()
                && handler.get("async").is_none()
        }
        _ => false,
    }
}

fn managed(handler: &Value, p: Provider, install: &Path) -> bool {
    let Some(command) = handler.get("command").and_then(Value::as_str) else {
        return false;
    };
    let Some(words) = shell_words(command) else {
        return false;
    };
    let mut digests = words
        .iter()
        .filter_map(|w| w.strip_prefix("CODEX_USAGE_PUBLISHER_SHA256="));
    if let Some(digest) = digests.next() {
        let script = words
            .iter()
            .find(|w| w.ends_with("/launch.py") || w.ends_with("/scripts/codex_usage_writer.py"));
        if digests.next().is_some()
            || p != Provider::Codex
            || script
                .and_then(|s| absolute(PathBuf::from(s)).ok())
                .is_none_or(|s| !pinned_legacy_digest_matches(install, &s, digest))
        {
            return false;
        }
    }
    // Custom interpreter names were supported by the previous installer. Its
    // exact signature is required before treating one as our managed hook.
    if words.first().map(String::as_str) == Some("PYTHONDONTWRITEBYTECODE=1") {
        let pinned = p == Provider::Codex
            && words
                .get(1)
                .is_some_and(|s| s.starts_with("CODEX_USAGE_PUBLISHER_SHA256="));
        let args = &words[1 + usize::from(pinned)..];
        if let [interpreter, script, tail @ ..] = args
            && Path::new(interpreter).is_absolute()
            && publisher_matches(handler, p, install, Path::new(script), tail)
            && fs::canonicalize(interpreter).is_ok_and(|path| {
                path.is_file()
                    && path
                        .file_name()
                        .and_then(|x| x.to_str())
                        .is_some_and(|name| name.to_ascii_lowercase().starts_with("python"))
            })
        {
            return true;
        }
    }
    let mut index = 0;
    if words.first().is_some_and(|word| word == "env") {
        index += 1;
    }
    while words.get(index).is_some_and(|word| {
        let Some((key, _)) = word.split_once('=') else {
            return false;
        };
        !key.is_empty()
            && key
                .chars()
                .enumerate()
                .all(|(i, c)| c == '_' || c.is_ascii_alphabetic() || (i > 0 && c.is_ascii_digit()))
    }) {
        index += 1;
    }
    let Some(exec) = words.get(index) else {
        return false;
    };
    let path = Path::new(exec);
    if path.is_absolute() {
        if p == Provider::Codex
            && index == 0
            && publisher_relative_path(install, path)
                .is_some_and(|relative| relative == Path::new(launcher::NAME))
            && words.get(1).is_some_and(|word| word == p.subcommand())
        {
            return publisher_matches(handler, p, install, path, &words[2..]);
        }
        let Ok(normalized) = absolute(path.to_path_buf()) else {
            return false;
        };
        let managed_release =
            publisher_relative_path(install, &normalized).is_some_and(|relative| {
                let parts: Vec<_> = relative.components().collect();
                parts.len() == 3
                    && parts[0].as_os_str() == "releases"
                    && parts[2].as_os_str() == "ai-usage-dashboard"
            });
        if managed_release && words.get(index + 1).is_some_and(|v| v == p.subcommand()) {
            return true;
        }
    }
    let python_name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
    if !python_name.to_ascii_lowercase().starts_with("python") {
        return false;
    }
    let Some(script) = words.get(index + 1) else {
        return false;
    };
    let raw = Path::new(script);
    if !raw.is_absolute() {
        return false;
    }
    let Ok(candidate) = absolute(raw.to_path_buf()) else {
        return false;
    };
    let Some(relative) = publisher_relative_path(install, &candidate) else {
        return false;
    };
    valid_legacy_args(p, &words[index + 2..])
        && ((p == Provider::Codex && relative == Path::new("launch.py"))
            || (candidate.file_name().and_then(|v| v.to_str()) == Some(p.legacy())
                && candidate
                    .parent()
                    .and_then(Path::file_name)
                    .and_then(|v| v.to_str())
                    == Some("scripts")))
}

// For compound commands, look for the configured launcher even if a
// redirection or shell operator prevents parsing the full argument list.
// Never evaluate a parameter's fallback expression or execute the command.
fn mentions_launcher(command: &str, publisher: &Path, roots: &[(&str, &str)]) -> bool {
    let unquoted = command.replace('"', "");
    if unquoted.split("${CODEX_HOME").skip(1).any(|tail| {
        tail.starts_with([':', '-', '?'])
            && tail.contains(&format!("}}/usage-publisher/{}", launcher::NAME))
    }) {
        return true;
    }
    std::iter::once(publisher.to_owned())
        .chain(fs::canonicalize(publisher).ok())
        .map(|dir| dir.join(launcher::NAME))
        .any(|path| {
            path.to_str()
                .is_some_and(|s| command.contains(s) || unquoted.contains(s))
                || roots.iter().any(|(alias, root)| {
                    path.strip_prefix(root).is_ok_and(|relative| {
                        unquoted.contains(&format!("{alias}/{}", relative.display()))
                    })
                })
        })
}

// A custom interpreter can use the same stable Python launcher as managed
// hooks. Keep that launcher intact unless every such consumer was identified.
fn has_unrecognized_codex_launcher_consumer(doc: &Value, publisher: &Path) -> bool {
    let Some(events) = doc.get("hooks").and_then(Value::as_object) else {
        return false;
    };
    let home = std::env::var("HOME").ok();
    let mut roots = Vec::new();
    if let Some(path) = home.as_deref().filter(|s| !s.is_empty()) {
        roots.extend([("~", path), ("$HOME", path), ("${HOME}", path)]);
    }
    // CODEX_HOME may only be set at hook runtime when installing with --codex-home.
    if let Some(path) = publisher.parent().and_then(Path::to_str) {
        roots.extend([("$CODEX_HOME", path), ("${CODEX_HOME}", path)]);
    }
    events
        .iter()
        .flat_map(|(event, groups)| {
            groups
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|group| group.get("hooks").and_then(Value::as_array))
                .flatten()
                .map(move |handler| (event, handler))
        })
        .any(|(event, handler)| {
            if Provider::Codex.events().contains(&event.as_str())
                && managed(handler, Provider::Codex, publisher)
            {
                return false;
            }
            let Some(command) = handler.get("command").and_then(Value::as_str) else {
                return false;
            };
            let Some(words) = shell_words_with_roots(command, &roots) else {
                return mentions_launcher(command, publisher, &roots);
            };
            let mut index = usize::from(words.first().is_some_and(|word| word == "env"));
            while words
                .get(index)
                .is_some_and(|word| word.split_once('=').is_some())
            {
                index += 1;
            }
            let Some(interpreter) = words.get(index) else {
                return false;
            };
            // The standard echo utility only prints its arguments.
            if interpreter == "echo"
                || ["/bin/echo", "/usr/bin/echo"].contains(&interpreter.as_str())
            {
                return false;
            }
            words[index..].iter().any(|script| {
                publisher_relative_path(publisher, Path::new(script))
                    .is_some_and(|path| path == Path::new(launcher::NAME))
            })
        })
}

// The Python installers emitted the same interpreter, script and database
// for every event. Match the exact group even if that interpreter is gone.
fn legacy_group(group: &Value, p: Provider, event: &str, publisher: &Path) -> Option<[String; 3]> {
    let handler = if p == Provider::Agy {
        group
    } else {
        if group.as_object()?.len() != 1 {
            return None;
        }
        let [handler] = group.get("hooks")?.as_array()?.as_slice() else {
            return None;
        };
        handler
    };
    let command = handler.get("command")?.as_str()?;
    let words = shell_words(command)?;
    let [env, interpreter, script, args @ ..] = words.as_slice() else {
        return None;
    };
    if env != "PYTHONDONTWRITEBYTECODE=1"
        || !Path::new(interpreter).is_absolute()
        || !publisher_matches(handler, p, publisher, Path::new(script), args)
    {
        return None;
    }
    let exact = match p {
        Provider::Codex => {
            let short = matches!(event, "Interrupt" | "SessionEnd");
            if publisher_relative_path(publisher, Path::new(script))? != Path::new(launcher::NAME)
                || args.last()? != if short { "2.5" } else { "25" }
            {
                return None;
            }
            json!({"type":"command","command":command,"timeout":if short {3} else {30},"async":false})
        }
        Provider::Claude => json!({"type":"command","command":command,"timeout":30,"async":true}),
        Provider::Agy => json!({"type":"command","command":command}),
    };
    (handler == &exact).then(|| [interpreter.clone(), script.clone(), args[1].clone()])
}

fn remove_complete_legacy_groups(doc: &mut Value, p: Provider, publisher: &Path) {
    let Some(events) = doc.get_mut("hooks").and_then(Value::as_object_mut) else {
        return;
    };
    let mut common = None::<std::collections::HashSet<[String; 3]>>;
    for event in p.events() {
        let matches = events
            .get(*event)
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(|group| legacy_group(group, p, event, publisher))
            .collect::<std::collections::HashSet<_>>();
        common = Some(match common {
            None => matches,
            Some(previous) => previous.intersection(&matches).cloned().collect(),
        });
    }
    let Some(common) = common.filter(|matches| !matches.is_empty()) else {
        return;
    };
    for event in p.events() {
        if let Some(groups) = events.get_mut(*event).and_then(Value::as_array_mut) {
            groups.retain(|group| {
                legacy_group(group, p, event, publisher)
                    .is_none_or(|signature| !common.contains(&signature))
            });
        }
    }
}

fn handler(command: &str, p: Provider, event: &str) -> Value {
    match p {
        Provider::Codex => {
            let short = matches!(event, "Interrupt" | "SessionEnd");
            json!({"type":"command","command":format!("{command} --deadline-seconds {}",if short{"2.5"}else{"25"}),"timeout":if short{3}else{30},"async":false})
        }
        Provider::Claude => json!({"type":"command","command":command,"timeout":30,"async":true}),
        Provider::Agy => json!({"type":"command","command":command}),
    }
}

fn merge_nested(
    existing: &Value,
    p: Provider,
    install: &Path,
    command: Option<&str>,
) -> Result<Value, String> {
    let mut doc = existing.clone();
    let root = doc
        .as_object_mut()
        .ok_or("Configuration must be an object")?;
    if !root.contains_key("hooks") && command.is_none() {
        return Ok(doc);
    }
    let hooks = root
        .entry("hooks")
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or("Existing hooks value must be an object")?;
    for event in p.events() {
        let groups = hooks
            .get(*event)
            .map(|v| {
                v.as_array()
                    .cloned()
                    .ok_or_else(|| format!("Existing {event} hooks must be a list"))
            })
            .transpose()?
            .unwrap_or_default();
        let desired = command.map(|c| handler(c, p, event));
        let own: Vec<_> = groups
            .iter()
            .filter_map(|g| g.get("hooks").and_then(Value::as_array))
            .flatten()
            .filter(|h| managed(h, p, install))
            .collect();
        if desired
            .as_ref()
            .is_some_and(|h| own.len() == 1 && own[0] == h)
        {
            continue;
        }
        let mut result = Vec::new();
        for mut group in groups {
            if let Some(handlers) = group.get_mut("hooks").and_then(Value::as_array_mut) {
                let old = handlers.len();
                handlers.retain(|h| !managed(h, p, install));
                if old != handlers.len() && handlers.is_empty() {
                    let obj = group.as_object().unwrap();
                    if obj.len() == 1
                        || (p == Provider::Claude
                            && obj.len() == 2
                            && obj
                                .get("matcher")
                                .is_some_and(|m| m.is_null() || m.as_str() == Some("")))
                    {
                        continue;
                    }
                }
            }
            result.push(group);
        }
        if let Some(h) = desired {
            result.push(json!({"hooks":[h]}));
        }
        if result.is_empty() {
            hooks.remove(*event);
        } else {
            hooks.insert((*event).to_string(), Value::Array(result));
        }
    }
    if hooks.is_empty() && command.is_none() {
        root.remove("hooks");
    }
    Ok(doc)
}

fn valid_flat(h: &Value) -> bool {
    let Some(o) = h.as_object() else { return false };
    if o.get("type").is_some_and(|v| v.as_str() != Some("command")) {
        return false;
    }
    if !o
        .get("command")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
    {
        return false;
    }
    if let Some(t) = o.get("timeout") {
        if !t.as_i64().is_some_and(|n| n > 0) {
            return false;
        }
    }
    true
}

fn validate_agy(doc: &Value) -> Result<(), String> {
    for (name, item) in doc
        .as_object()
        .ok_or("Antigravity hooks must be an object")?
    {
        let entry = item
            .as_object()
            .ok_or_else(|| format!("Hook entry {name:?} must be an object"))?;
        for (event, config) in entry {
            if event == "enabled" {
                if !config.is_boolean() {
                    return Err(format!("{name}/enabled must be boolean"));
                }
                continue;
            }
            let items = config
                .as_array()
                .ok_or_else(|| format!("{name}/{event} must be an array"))?;
            if ["PreInvocation", "PostInvocation", "Stop"].contains(&event.as_str()) {
                for h in items {
                    if !valid_flat(h) || h.get("hooks").is_some() || h.get("matcher").is_some() {
                        return Err(format!("Malformed {name}/{event} hook"));
                    }
                }
            }
            if ["PreToolUse", "PostToolUse"].contains(&event.as_str()) {
                for group in items {
                    let g = group
                        .as_object()
                        .ok_or_else(|| format!("Malformed {name}/{event} matcher"))?;
                    if g.get("matcher").is_some_and(|m| !m.is_string()) {
                        return Err(format!("Malformed {name}/{event} matcher"));
                    }
                    let hs = g
                        .get("hooks")
                        .and_then(Value::as_array)
                        .ok_or_else(|| format!("Missing {name}/{event} hooks"))?;
                    if hs.is_empty() || !hs.iter().all(valid_flat) {
                        return Err(format!("Malformed {name}/{event} handlers"));
                    }
                }
            }
        }
    }
    Ok(())
}

fn merge_agy(existing: &Value, install: &Path, command: Option<&str>) -> Result<Value, String> {
    let mut doc = existing.clone();
    let root = doc
        .as_object_mut()
        .ok_or("Configuration must be an object")?;
    if let Some(c) = command {
        root.insert("agy-token-tracker".into(),json!({"enabled":true,"PostInvocation":[handler(c,Provider::Agy,"PostInvocation")],"Stop":[handler(c,Provider::Agy,"Stop")]}));
    } else if let Some(entry) = root
        .get_mut("agy-token-tracker")
        .and_then(Value::as_object_mut)
    {
        let mut removed = false;
        for event in ["PreInvocation", "PostInvocation", "Stop"] {
            if let Some(list) = entry.get_mut(event).and_then(Value::as_array_mut) {
                let old = list.len();
                list.retain(|h| !managed(h, Provider::Agy, install));
                removed |= old != list.len();
                if old != 0 && list.is_empty() {
                    entry.remove(event);
                }
            }
        }
        for event in ["PreToolUse", "PostToolUse"] {
            if let Some(list) = entry.get_mut(event).and_then(Value::as_array_mut) {
                list.retain_mut(|group| {
                    if let Some(hs) = group.get_mut("hooks").and_then(Value::as_array_mut) {
                        let old = hs.len();
                        hs.retain(|h| !managed(h, Provider::Agy, install));
                        if old != hs.len() {
                            removed = true;
                            return !hs.is_empty();
                        }
                    }
                    true
                });
                if list.is_empty() {
                    entry.remove(event);
                }
            }
        }
        if removed && entry.keys().all(|k| k == "enabled") {
            root.remove("agy-token-tracker");
        }
    }
    validate_agy(&doc)?;
    Ok(doc)
}

fn checked_directory(path: &Path) -> Result<(), String> {
    match fs::symlink_metadata(path) {
        Ok(m) if !m.file_type().is_dir() => Err(format!(
            "Refusing non-directory or symlink: {}",
            path.display()
        )),
        Ok(_) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("Cannot inspect {}: {e}", path.display())),
    }
}
fn temp_name(path: &Path, label: &str) -> PathBuf {
    path.join(format!(
        ".{label}-{}-{}",
        std::process::id(),
        NEXT_TEMP.fetch_add(1, Ordering::Relaxed)
    ))
}
fn create_file(path: &Path, mode: u32) -> std::io::Result<File> {
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    opts.mode(mode);
    #[cfg(not(unix))]
    let _ = mode;
    opts.open(path)
}
fn digest(path: &Path) -> Result<String, String> {
    let mut f =
        File::open(path).map_err(|e| format!("Cannot read executable {}: {e}", path.display()))?;
    let mut sha = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f.read(&mut buf).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        sha.update(&buf[..n]);
    }
    Ok(format!("{:x}", sha.finalize()))
}

fn write_atomic(
    path: &Path,
    previous: Option<&[u8]>,
    value: &Value,
) -> Result<Option<PathBuf>, String> {
    let parent = path.parent().ok_or("Configuration has no parent")?;
    fs::create_dir_all(parent).map_err(|e| format!("Cannot create {}: {e}", parent.display()))?;
    let tmp = temp_name(parent, "hook-settings");
    let mut f = create_file(&tmp, 0o600).map_err(|e| format!("Cannot stage settings: {e}"))?;
    let result = (|| {
        let mut bytes = serde_json::to_vec_pretty(value).map_err(|e| e.to_string())?;
        bytes.push(b'\n');
        f.write_all(&bytes)
            .and_then(|_| f.sync_all())
            .map_err(|e| format!("Cannot stage settings: {e}"))?;
        #[cfg(unix)]
        if let Ok(meta) = fs::symlink_metadata(path) {
            if !meta.file_type().is_file() {
                return Err(format!(
                    "Refusing non-regular configuration file {}",
                    path.display()
                ));
            }
            fs::set_permissions(
                &tmp,
                fs::Permissions::from_mode(meta.permissions().mode() & 0o777),
            )
            .map_err(|e| e.to_string())?;
        }
        let current = match fs::symlink_metadata(path) {
            Ok(meta) if meta.file_type().is_file() => {
                Some(fs::read(path).map_err(|e| e.to_string())?)
            }
            Ok(_) => {
                return Err(format!(
                    "Refusing non-regular configuration file {}",
                    path.display()
                ));
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
            Err(e) => return Err(e.to_string()),
        };
        if current.as_deref() != previous {
            return Err(format!(
                "Configuration changed during installation: {}",
                path.display()
            ));
        }
        let mut backup = None;
        if let Some(data) = previous {
            let candidate = parent.join(format!(
                "{}.{}.{}.bak",
                path.file_name().unwrap_or_default().to_string_lossy(),
                Utc::now().format("%Y%m%dT%H%M%S%.6fZ"),
                NEXT_TEMP.fetch_add(1, Ordering::Relaxed)
            ));
            let mut b =
                create_file(&candidate, 0o600).map_err(|e| format!("Cannot create backup: {e}"))?;
            b.write_all(data)
                .and_then(|_| b.sync_all())
                .map_err(|e| format!("Cannot write backup: {e}"))?;
            backup = Some(candidate);
        }
        fs::rename(&tmp, path).map_err(|e| format!("Cannot publish settings: {e}"))?;
        Ok(backup)
    })();
    if tmp.exists() {
        let _ = fs::remove_file(tmp);
    }
    result
}

fn copy_verified(source: &Path, dest: &Path, hash: &str) -> Result<(), String> {
    let mut input = File::open(source).map_err(|e| e.to_string())?;
    let mut output = create_file(dest, 0o700).map_err(|e| e.to_string())?;
    let copied = std::io::copy(&mut input, &mut output)
        .and_then(|_| output.sync_all())
        .map_err(|e| e.to_string())
        .and_then(|_| digest(dest));
    if !matches!(&copied, Ok(actual) if actual == hash) {
        let _ = fs::remove_file(dest);
        return Err(copied
            .err()
            .unwrap_or_else(|| "Publisher executable changed while copying".into()));
    }
    Ok(())
}

fn existing_release(install: &Path, hash: &str) -> Result<Option<PathBuf>, String> {
    let releases = install.join("releases");
    for p in [install, releases.as_path()] {
        checked_directory(p)?;
    }
    let version = releases.join(hash);
    checked_directory(&version)?;
    let exe = version.join("ai-usage-dashboard");
    if version.exists() {
        if !fs::symlink_metadata(&exe).is_ok_and(|m| m.file_type().is_file())
            || digest(&exe)? != hash
        {
            return Err(format!(
                "Existing publisher release is corrupt: {}",
                version.display()
            ));
        }
        return Ok(Some(exe));
    }
    Ok(None)
}

fn release(install: &Path, source: &Path, hash: &str) -> Result<PathBuf, String> {
    if let Some(exe) = existing_release(install, hash)? {
        return Ok(exe);
    }
    let releases = install.join("releases");
    let version = releases.join(hash);
    let exe = version.join("ai-usage-dashboard");
    fs::create_dir_all(&releases).map_err(|e| format!("Cannot create releases: {e}"))?;
    let stage = temp_name(&releases, "release");
    fs::create_dir(&stage).map_err(|e| format!("Cannot stage release: {e}"))?;
    let result = (|| {
        let dest = stage.join("ai-usage-dashboard");
        copy_verified(source, &dest, hash)?;
        match fs::rename(&stage, &version) {
            Ok(()) => Ok(()),
            Err(_) if version.is_dir() && !version.is_symlink() && digest(&exe)? == hash => Ok(()),
            Err(e) => Err(format!("Cannot publish release: {e}")),
        }?;
        Ok(exe)
    })();
    if stage.exists() {
        let _ = fs::remove_dir_all(stage);
    }
    result
}

struct HookPlan {
    config: PathBuf,
    publisher: PathBuf,
    existing: Value,
    original: Option<Vec<u8>>,
    merged: Value,
    hash: String,
}

fn plan(p: Provider, options: &Options, source: &Path) -> Result<HookPlan, String> {
    let config = p.config(&options.home);
    let publisher = options.home.join("usage-publisher");
    if p == Provider::Agy {
        checked_directory(&options.home.join("config"))?;
    }
    let (existing, original) = read_document(&config)?;
    checked_directory(&publisher)?;
    checked_directory(&publisher.join("releases"))?;
    let mut identified = existing.clone();
    if p == Provider::Codex {
        let installed = if options.uninstall {
            // Removing our commands must remain possible if the executable
            // has gone missing or been replaced by an unrelated file.
            launcher::installed(&publisher).unwrap_or(None)
        } else {
            launcher::installed(&publisher)?
        };
        if installed.is_some() {
            // Also repair older upgrades which already switched the binary.
            remove_complete_legacy_groups(&mut identified, p, &publisher);
        }
        if !options.uninstall
            && installed.as_deref() == Some(launcher::LEGACY)
            && has_unrecognized_codex_launcher_consumer(&identified, &publisher)
        {
            return Err("Cannot replace the Python launcher while an unrecognized hook uses it. Update that hook before installing.".into());
        }
    } else if p == Provider::Claude {
        remove_complete_legacy_groups(&mut identified, p, &publisher);
    }
    let hash = if options.uninstall {
        String::new()
    } else {
        digest(source)?
    };
    let program = if p == Provider::Codex {
        publisher.join(launcher::NAME)
    } else {
        publisher
            .join("releases")
            .join(&hash)
            .join("ai-usage-dashboard")
    };
    let command = if options.uninstall {
        None
    } else {
        let mut parts = vec![
            program
                .to_str()
                .ok_or("Publisher path is not valid UTF-8")?
                .to_string(),
            p.subcommand().into(),
            "--db".into(),
            options
                .database
                .to_str()
                .ok_or("Database path is not valid UTF-8")?
                .to_string(),
        ];
        if p == Provider::Agy {
            parts.extend([
                "--gemini-home".into(),
                options
                    .home
                    .to_str()
                    .ok_or("Home path is not valid UTF-8")?
                    .to_string(),
            ]);
        }
        Some(
            parts
                .iter()
                .map(|s| shell_quote(s))
                .collect::<Vec<_>>()
                .join(" "),
        )
    };
    let merged = if p == Provider::Agy {
        merge_agy(&identified, &publisher, command.as_deref())?
    } else {
        merge_nested(&identified, p, &publisher, command.as_deref())?
    };
    Ok(HookPlan {
        config,
        publisher,
        existing,
        original,
        merged,
        hash,
    })
}

fn install(p: Provider, options: &Options, source: &Path) -> Result<(), String> {
    let HookPlan {
        config,
        publisher,
        existing,
        original,
        merged,
        hash,
    } = plan(p, options, source)?;
    if options.dry_run {
        println!(
            "{}",
            serde_json::to_string_pretty(if p == Provider::Agy {
                &merged
            } else {
                merged.get("hooks").unwrap_or(&Value::Null)
            })
            .map_err(|e| e.to_string())?
        );
        return Ok(());
    }
    let publish = || {
        if merged != existing {
            write_atomic(&config, original.as_deref(), &merged)
        } else {
            Ok(None)
        }
    };
    let backup = if options.uninstall {
        publish()?
    } else {
        let frozen = release(&publisher, source, &hash)?;
        if p == Provider::Codex {
            launcher::activate(&publisher, &frozen, &hash, publish)?
        } else {
            publish()?
        }
    };
    if merged != existing {
        if let Some(backup) = backup {
            println!("Previous settings backed up to {}", backup.display());
        }
        println!("Updated hooks {}", config.display());
        if p == Provider::Codex && !options.uninstall {
            println!("Review and trust the exact definitions with /hooks in Codex CLI.")
        }
    } else {
        println!("Hooks are already up to date.");
    }
    Ok(())
}

/// Install or remove the explicit native capture hooks. Nothing runs at startup.
pub fn run(provider: &str, args: &[String]) -> Result<(), String> {
    let p = Provider::parse(provider)?;
    let opts = options(p, args)?;
    let source =
        std::env::current_exe().map_err(|e| format!("Cannot locate current executable: {e}"))?;
    install(p, &opts, &source)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn opts(home: &Path) -> Options {
        Options {
            home: home.to_path_buf(),
            database: home.join("history with spaces.db"),
            dry_run: false,
            uninstall: false,
        }
    }
    fn fixture() -> (tempfile::TempDir, PathBuf) {
        let t = tempfile::tempdir().unwrap();
        let exe = t.path().join("source");
        fs::write(&exe, b"compiled executable test").unwrap();
        (t, exe)
    }
    #[test]
    #[cfg(unix)]
    fn codex_upgrade_keeps_all_commands_and_activates_the_new_release() {
        use std::os::unix::fs::MetadataExt;
        let (t, source) = fixture();
        let home = t.path().join("Codex ' upgrade");
        let options = opts(&home);
        let config = home.join("hooks.json");
        let publisher = home.join("usage-publisher");
        let path = publisher.join("launch.py");
        fs::write(&source, "#!/bin/sh\necho first\n").unwrap();
        install(Provider::Codex, &options, &source).unwrap();
        let first = fs::read(&config).unwrap();
        let doc: Value = serde_json::from_slice(&first).unwrap();
        let inode = fs::metadata(&config).unwrap().ino();
        let run = |command: &str| {
            let out = std::process::Command::new("/bin/sh")
                .args(["-c", command])
                .output()
                .unwrap();
            assert!(out.status.success());
            String::from_utf8(out.stdout).unwrap()
        };
        let commands: Vec<_> = Provider::Codex
            .events()
            .iter()
            .map(|event| {
                doc["hooks"][*event][0]["hooks"][0]["command"]
                    .as_str()
                    .unwrap()
            })
            .collect();
        assert_eq!(commands.len(), 4);
        assert_eq!(run(commands[0]), "first\n");
        let old = publisher
            .join("releases")
            .join(digest(&source).unwrap())
            .join("ai-usage-dashboard");
        fs::write(&source, "#!/bin/sh\necho second\n").unwrap();
        install(Provider::Codex, &options, &source).unwrap();
        assert_eq!(
            fs::read(&config).unwrap(),
            first,
            "hook definitions changed"
        );
        assert_eq!(fs::metadata(&config).unwrap().ino(), inode);
        assert_eq!(fs::read_to_string(old).unwrap(), "#!/bin/sh\necho first\n");
        for command in commands {
            let argv = shell_words(command).unwrap();
            assert_eq!(Path::new(&argv[0]), path);
            assert_eq!(argv[1], "codex-hook");
            assert_eq!(run(command), "second\n");
        }
        assert!(!path.is_symlink());
        assert_eq!(digest(&path).unwrap(), digest(&source).unwrap());
    }

    #[test]
    fn codex_migrates_versioned_commands_once_and_keeps_unrelated_entries() {
        let (t, source) = fixture();
        let home = t.path().join("codex");
        let publisher = home.join("usage-publisher");
        let config = home.join("hooks.json");
        let mut options = opts(&home);
        let old = release(&publisher, &source, &digest(&source).unwrap()).unwrap();
        let old_command = format!(
            "{} codex-hook --db {}",
            shell_quote(old.to_str().unwrap()),
            shell_quote(options.database.to_str().unwrap())
        );
        let original = merge_nested(
            &json!({"hooks":{"Stop":[{"hooks":[{"type":"command","command":"keep"}]}]}}),
            Provider::Codex,
            &publisher,
            Some(&old_command),
        )
        .unwrap();
        fs::write(&config, serde_json::to_vec(&original).unwrap()).unwrap();
        fs::write(&source, b"new publisher build").unwrap();
        install(Provider::Codex, &options, &source).unwrap();
        let after = fs::read(&config).unwrap();
        let doc: Value = serde_json::from_slice(&after).unwrap();
        assert!(!doc.to_string().contains("/releases/"));
        assert_eq!(doc.to_string().matches("launch.py codex-hook").count(), 4);
        assert_eq!(fs::read(&old).unwrap(), b"compiled executable test");
        install(Provider::Codex, &options, &source).unwrap();
        assert_eq!(fs::read(&config).unwrap(), after);
        options.uninstall = true;
        install(Provider::Codex, &options, &source).unwrap();
        let remaining: Value = serde_json::from_slice(&fs::read(config).unwrap()).unwrap();
        assert_eq!(
            remaining,
            json!({"hooks":{"Stop":[{"hooks":[{"type":"command","command":"keep"}]}]}})
        );
    }

    #[test]
    fn conflicting_settings_update_restores_the_previous_codex_launcher() {
        let (t, source) = fixture();
        let home = t.path().join("codex");
        let publisher = home.join("usage-publisher");
        let config = home.join("hooks.json");
        install(Provider::Codex, &opts(&home), &source).unwrap();
        let original = fs::read(&config).unwrap();
        let launcher = publisher.join("launch.py");
        let before = fs::read(&launcher).unwrap();
        fs::write(&source, b"new publisher build").unwrap();
        let hash = digest(&source).unwrap();
        let next = release(&publisher, &source, &hash).unwrap();
        let err = launcher::activate(&publisher, &next, &hash, || {
            assert_eq!(fs::read(&launcher).unwrap(), b"new publisher build");
            fs::write(&config, b"{\"user_change\":true}").unwrap();
            write_atomic(&config, Some(&original), &json!({}))
        })
        .unwrap_err();
        assert!(err.contains("changed during installation"));
        assert_eq!(fs::read(config).unwrap(), b"{\"user_change\":true}");
        assert_eq!(fs::read(launcher).unwrap(), before);
    }

    #[test]
    fn codex_preserves_the_recognized_python_launcher_on_migration() {
        let (t, source) = fixture();
        let home = t.path().join("codex");
        let publisher = home.join("usage-publisher");
        fs::create_dir_all(&publisher).unwrap();
        let legacy = include_bytes!("../test/fixtures/legacy_codex_launcher.txt");
        let launcher = publisher.join("launch.py");
        fs::write(&launcher, legacy).unwrap();
        let mut options = opts(&home);
        options.dry_run = true;
        install(Provider::Codex, &options, &source).unwrap();
        assert_eq!(fs::read(&launcher).unwrap(), legacy);
        assert!(!home.join("hooks.json").exists());
        options.dry_run = false;
        install(Provider::Codex, &options, &source).unwrap();
        assert_eq!(fs::read(&launcher).unwrap(), fs::read(&source).unwrap());
        assert!(fs::read_dir(publisher).unwrap().flatten().any(|entry| {
            entry.file_name().to_string_lossy().ends_with(".bak")
                && fs::read(entry.path()).unwrap() == legacy
        }));
    }

    #[test]
    #[cfg(unix)]
    fn codex_does_not_take_over_an_unknown_launcher_or_symlink() {
        let (t, source) = fixture();
        let home = t.path().join("codex");
        let publisher = home.join("usage-publisher");
        fs::create_dir_all(&publisher).unwrap();
        let path = publisher.join("launch.py");
        fs::write(&path, "my own script").unwrap();
        assert!(install(Provider::Codex, &opts(&home), &source).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "my own script");
        fs::remove_file(&path).unwrap();
        std::os::unix::fs::symlink(&source, &path).unwrap();
        assert!(install(Provider::Codex, &opts(&home), &source).is_err());
        assert_eq!(fs::read_link(&path).unwrap(), source);
        assert!(!home.join("hooks.json").exists());
    }
    #[test]
    fn codex_preserves_custom_hooks_replaces_legacy_and_is_idempotent() {
        let (t, exe) = fixture();
        let home = t.path().join("codex home");
        fs::create_dir(&home).unwrap();
        let old = home.join("usage-publisher/launch.py");
        let doc = json!({"extra":"keep","hooks":{"Stop":[{"matcher":"X","hooks":[{"command":"other"}]},{"hooks":[{"command":format!("PYTHONDONTWRITEBYTECODE=1 python3 {} --db /old --deadline-seconds 25",shell_quote(old.to_str().unwrap()))}]}]}});
        let original = serde_json::to_vec(&doc).unwrap();
        fs::write(home.join("hooks.json"), &original).unwrap();
        install(Provider::Codex, &opts(&home), &exe).unwrap();
        let result: Value =
            serde_json::from_slice(&fs::read(home.join("hooks.json")).unwrap()).unwrap();
        assert_eq!(result["extra"], "keep");
        assert_eq!(result["hooks"]["Stop"][0]["hooks"][0]["command"], "other");
        for e in Provider::Codex.events() {
            let h =
                &result["hooks"][*e][result["hooks"][*e].as_array().unwrap().len() - 1]["hooks"][0];
            assert!(managed(h, Provider::Codex, &home.join("usage-publisher")));
            assert_eq!(h["async"], false);
            assert_eq!(
                h["timeout"],
                if ["Interrupt", "SessionEnd"].contains(e) {
                    3
                } else {
                    30
                }
            );
        }
        let backups: Vec<_> = fs::read_dir(&home)
            .unwrap()
            .filter_map(Result::ok)
            .filter(|e| e.file_name().to_string_lossy().ends_with(".bak"))
            .collect();
        assert_eq!(backups.len(), 1);
        assert_eq!(fs::read(backups[0].path()).unwrap(), original);
        let before = fs::read(home.join("hooks.json")).unwrap();
        install(Provider::Codex, &opts(&home), &exe).unwrap();
        assert_eq!(before, fs::read(home.join("hooks.json")).unwrap());
        assert_eq!(
            fs::read_dir(&home)
                .unwrap()
                .filter_map(Result::ok)
                .filter(|e| e.file_name().to_string_lossy().ends_with(".bak"))
                .count(),
            1
        );
    }
    #[test]
    fn dry_run_and_uninstall_only_change_ours() {
        let (t, exe) = fixture();
        let home = t.path().join("Claude 'home");
        let mut o = opts(&home);
        o.dry_run = true;
        install(Provider::Claude, &o, &exe).unwrap();
        assert!(!home.exists());
        o.dry_run = false;
        install(Provider::Claude, &o, &exe).unwrap();
        let file = home.join("settings.json");
        let mut d: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        d["hooks"]["Stop"]
            .as_array_mut()
            .unwrap()
            .push(json!({"matcher":"Bash","hooks":[{"command":"keep"}]}));
        fs::write(&file, serde_json::to_vec(&d).unwrap()).unwrap();
        o.uninstall = true;
        install(Provider::Claude, &o, &exe).unwrap();
        let after: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        assert_eq!(after["hooks"]["Stop"][0]["hooks"][0]["command"], "keep");
        assert!(after["hooks"].get("SubagentStop").is_none());
    }
    #[test]
    fn agy_preserves_other_entries_and_refuses_malformed_hooks() {
        let (t, exe) = fixture();
        let home = t.path().join("gemini");
        fs::create_dir_all(home.join("config")).unwrap();
        let file = home.join("config/hooks.json");
        let d = json!({"unrelated":{"enabled":true,"Stop":[{"command":"keep"}]},"agy-token-tracker":{"enabled":true,"Stop":[{"command":"old"}]}});
        fs::write(&file, serde_json::to_vec(&d).unwrap()).unwrap();
        install(Provider::Agy, &opts(&home), &exe).unwrap();
        let a: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        assert_eq!(a["unrelated"], d["unrelated"]);
        assert!(managed(
            &a["agy-token-tracker"]["Stop"][0],
            Provider::Agy,
            &home.join("usage-publisher")
        ));
        fs::write(&file, br#"{"unrelated":{"enabled":"wrong"}}"#).unwrap();
        assert!(install(Provider::Agy, &opts(&home), &exe).is_err());
        assert_eq!(
            fs::read(&file).unwrap(),
            br#"{"unrelated":{"enabled":"wrong"}}"#
        );
    }
    #[test]
    fn existing_corrupt_release_and_symlinked_config_are_rejected() {
        let (t, exe) = fixture();
        let home = t.path().join("codex");
        fs::create_dir(&home).unwrap();
        let o = opts(&home);
        install(Provider::Codex, &o, &exe).unwrap();
        let hash = digest(&exe).unwrap();
        fs::write(
            home.join("usage-publisher/releases")
                .join(hash)
                .join("ai-usage-dashboard"),
            b"bad",
        )
        .unwrap();
        assert!(
            install(Provider::Codex, &o, &exe)
                .unwrap_err()
                .contains("corrupt")
        );
        #[cfg(unix)]
        {
            fs::remove_file(home.join("hooks.json")).unwrap();
            std::os::unix::fs::symlink(&exe, home.join("hooks.json")).unwrap();
            assert!(
                install(Provider::Codex, &o, &exe)
                    .unwrap_err()
                    .contains("non-regular")
            );
            assert_eq!(fs::read(&exe).unwrap(), b"compiled executable test");
        }
    }

    #[test]
    #[cfg(unix)]
    fn installed_commands_execute_frozen_binary_with_quoted_arguments() {
        use std::os::unix::fs::PermissionsExt;
        use std::process::Command;
        let (t, source) = fixture();
        fs::write(&source, "#!/bin/sh\nprintf '%s\\n' \"$@\"\n").unwrap();
        fs::set_permissions(&source, fs::Permissions::from_mode(0o700)).unwrap();
        let home = t.path().join("Codex ' quoted home");
        install(Provider::Codex, &opts(&home), &source).unwrap();
        fs::write(&source, "#!/bin/sh\nexit 42\n").unwrap();
        let result: Value =
            serde_json::from_slice(&fs::read(home.join("hooks.json")).unwrap()).unwrap();
        let command = result["hooks"]["Stop"][0]["hooks"][0]["command"]
            .as_str()
            .unwrap();
        let result = Command::new("/bin/sh")
            .arg("-c")
            .arg(command)
            .output()
            .unwrap();
        assert!(result.status.success());
        let args = String::from_utf8(result.stdout).unwrap();
        assert_eq!(
            args,
            format!(
                "codex-hook\n--db\n{}\n--deadline-seconds\n25\n",
                home.join("history with spaces.db").display()
            )
        );
    }

    #[test]
    fn unrelated_commands_containing_a_publisher_path_remain_intact() {
        let install = Path::new("/tmp/publisher");
        let unrelated = json!({"command":"echo /tmp/publisher/launch.py"});
        assert!(!managed(&unrelated, Provider::Codex, install));
        let traversing =
            json!({"command":"python3 /tmp/publisher/../scripts/codex_usage_writer.py"});
        assert!(!managed(&traversing, Provider::Codex, install));
        let old = json!({"command":"env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 /tmp/publisher/launch.py --db /tmp/test --deadline-seconds 25"});
        assert!(managed(&old, Provider::Codex, install));
    }
    #[test]
    #[cfg(unix)]
    fn custom_alias_does_not_claim_non_installer_handlers() {
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let python = tmp.path().join("python3");
        fs::write(&python, b"fixture").unwrap();
        let alias = tmp.path().join("runtime");
        symlink(python, &alias).unwrap();
        let install = Path::new("/tmp/publisher");
        let codex = |tail: &str| {
            format!(
                "PYTHONDONTWRITEBYTECODE=1 {} /tmp/publisher/launch.py {tail}",
                alias.display()
            )
        };
        let base = codex("--db /tmp/db --deadline-seconds 25");
        let digest = "a".repeat(64);
        let claude = |path: &str, args: &str| {
            format!(
                "PYTHONDONTWRITEBYTECODE=1 {} {path} {args}",
                alias.display()
            )
        };
        for handler in [
            json!({"type":"http", "command":base}),
            json!({"type":"command", "command":base,"timeout":2}),
            json!({"type":"command", "command":base,"async":true}),
            json!({"type":"command", "command":codex("--db relative.db --deadline-seconds 25")}),
            json!({"type":"command", "command":codex("--db /tmp/db --deadline-seconds 17")}),
        ] {
            assert!(!managed(&handler, Provider::Codex, install), "{handler}");
        }
        for handler in [
            json!({"type":"command", "command":claude("/tmp/publisher/random/scripts/claude_usage_writer.py", "--db /tmp/db")}),
            json!({"type":"command", "command":claude(&format!("/tmp/publisher/releases/{digest}/scripts/claude_usage_writer.py"), "")}),
            json!({"type":"command", "command":claude(&format!("/tmp/publisher/releases/{digest}/scripts/claude_usage_writer.py"), "--db /tmp/db"), "async":false}),
        ] {
            assert!(!managed(&handler, Provider::Claude, install), "{handler}");
        }
    }

    #[test]
    #[cfg(unix)]
    fn custom_interpreters_require_the_previous_installers_exact_command_shape() {
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let python = tmp.path().join("python3");
        fs::write(&python, b"fixture").unwrap();
        let runtime = tmp.path().join("custom-runtime");
        symlink(&python, &runtime).unwrap();
        let install = Path::new("/tmp/publisher");
        let digest = "a".repeat(64);
        let positive = [
            (
                Provider::Codex,
                format!(
                    "PYTHONDONTWRITEBYTECODE=1 {} /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25",
                    runtime.display()
                ),
            ),
            (
                Provider::Codex,
                format!(
                    "PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={digest} {} /tmp/publisher/releases/{digest}/scripts/codex_usage_writer.py --db /tmp/db --deadline-seconds 2.5",
                    runtime.display()
                ),
            ),
            (
                Provider::Claude,
                format!(
                    "PYTHONDONTWRITEBYTECODE=1 {} /tmp/publisher/releases/{digest}/scripts/claude_usage_writer.py --db /tmp/db",
                    runtime.display()
                ),
            ),
            (
                Provider::Agy,
                format!(
                    "PYTHONDONTWRITEBYTECODE=1 {} /tmp/publisher/releases/{digest}/scripts/agy_usage_writer.py --db /tmp/db --gemini-home /tmp",
                    runtime.display()
                ),
            ),
        ];
        for (provider, cmd) in positive {
            assert!(
                managed(&json!({"type":"command", "command":cmd}), provider, install),
                "{cmd}"
            );
        }
        let bad_digest = format!(
            "PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={} {} /tmp/publisher/releases/{digest}/scripts/codex_usage_writer.py --db /tmp/db --deadline-seconds 25",
            "b".repeat(64),
            runtime.display()
        );
        assert!(!managed(
            &json!({"type":"command", "command":bad_digest}),
            Provider::Codex,
            install
        ));
        let missing_interpreter = "PYTHONDONTWRITEBYTECODE=1 /opt/interpreter /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25";
        assert!(!managed(
            &json!({"type":"command", "command":missing_interpreter}),
            Provider::Codex,
            install
        ));
        for tail in ["--deadline-seconds NaN", "--deadline-seconds 25 --extra"] {
            let cmd = format!(
                "PYTHONDONTWRITEBYTECODE=1 {} /tmp/publisher/launch.py --db /tmp/db {tail}",
                runtime.display()
            );
            assert!(!managed(
                &json!({"type":"command", "command":cmd}),
                Provider::Codex,
                install
            ));
        }
        for cmd in [
            "/opt/interpreter /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25",
            "PYTHONDONTWRITEBYTECODE=1 /usr/bin/echo /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25",
            "PYTHONDONTWRITEBYTECODE=1 /bin/sh /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25",
            "PYTHONDONTWRITEBYTECODE=1 /opt/interpreter /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25 --extra",
            "PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 /tmp/publisher/launch.py --db /tmp/db --deadline-seconds 25 --extra",
            "PYTHONDONTWRITEBYTECODE=1 /opt/interpreter /tmp/publisher/launch.py --db /tmp/db --deadline-seconds NaN",
            "PYTHONDONTWRITEBYTECODE=1 /opt/interpreter /tmp/other/launch.py --db /tmp/db --deadline-seconds 25",
            "PYTHONDONTWRITEBYTECODE=1 /opt/interpreter /tmp/publisher/../other/launch.py --db /tmp/db --deadline-seconds 25",
        ] {
            assert!(
                !managed(
                    &json!({"type":"command", "command":cmd}),
                    Provider::Codex,
                    install
                ),
                "{cmd}"
            );
        }
    }

    #[test]
    #[cfg(unix)]
    fn pinned_launcher_only_matches_current_release() {
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let install = tmp.path().join("publisher");
        fs::create_dir(&install).unwrap();
        let python = tmp.path().join("python3");
        fs::write(&python, b"fixture").unwrap();
        let runtime = tmp.path().join("custom-runtime");
        symlink(&python, &runtime).unwrap();
        let digest = "a".repeat(64);
        symlink(Path::new("releases").join(&digest), install.join("current")).unwrap();
        let command = |pin: &str, executable: &Path| {
            format!(
                "PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={pin} {} {} --db /tmp/db --deadline-seconds 25",
                executable.display(),
                install.join("launch.py").display()
            )
        };
        assert!(managed(
            &json!({"type":"command", "command":command(&digest, &runtime)}),
            Provider::Codex,
            &install
        ));
        assert!(!managed(
            &json!({"type":"command", "command":command(&"b".repeat(64), &runtime)}),
            Provider::Codex,
            &install
        ));
        assert!(!managed(
            &json!({"command":command(&"b".repeat(64), &python)}),
            Provider::Codex,
            &install
        ));
        let double = format!(
            "PYTHONDONTWRITEBYTECODE=1 CODEX_USAGE_PUBLISHER_SHA256={digest} CODEX_USAGE_PUBLISHER_SHA256={} {} {} --db /tmp/db --deadline-seconds 25",
            "b".repeat(64),
            python.display(),
            install.join("launch.py").display()
        );
        assert!(!managed(
            &json!({"command":double}),
            Provider::Codex,
            &install
        ));
    }

    #[test]
    #[cfg(unix)]
    fn agy_symlinked_config_directory_is_rejected() {
        let (t, source) = fixture();
        let home = t.path().join("home");
        fs::create_dir(&home).unwrap();
        let actual = t.path().join("actual");
        fs::create_dir(&actual).unwrap();
        std::os::unix::fs::symlink(&actual, home.join("config")).unwrap();
        assert!(
            install(Provider::Agy, &opts(&home), &source)
                .unwrap_err()
                .contains("symlink")
        );
        assert!(!actual.join("hooks.json").exists());
    }
    #[test]
    fn quote_roundtrips_and_rejects_compound_commands() {
        for s in ["hello", "path with spaces", "a'b", "x\"y", ""] {
            assert_eq!(shell_words(&shell_quote(s)).unwrap(), vec![s.to_string()]);
        }
        assert!(shell_words("a; touch other").is_none());
        assert!(shell_words("python3 /tmp/publisher/launch.py\necho other").is_none());
    }
}
