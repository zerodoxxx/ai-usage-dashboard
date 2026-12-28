//! Public-boundary regressions for installer paths and legacy hook ownership.
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    process::{Command, Output},
};

struct Fixture {
    root: tempfile::TempDir,
}

#[cfg(unix)]
fn interpreter(f: &Fixture) -> PathBuf {
    use std::os::unix::fs::symlink;
    let python = f.home().join("python3");
    fs::write(&python, b"test fixture").unwrap();
    let alias = f.home().join("custom-runtime");
    symlink(&python, &alias).unwrap();
    alias
}
impl Fixture {
    fn new() -> Self {
        Self {
            root: tempfile::tempdir().unwrap(),
        }
    }
    fn home(&self) -> &Path {
        self.root.path()
    }
    fn run(&self, args: &[&str], vars: &[(&str, &str)]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
            .env_clear()
            .current_dir(self.home())
            .env("HOME", self.home())
            .env("PATH", "/usr/bin:/bin")
            .envs(vars.iter().copied())
            .args(["install-hooks"])
            .args(args)
            .output()
            .unwrap()
    }
    fn call(&self, args: &[&str], vars: &[(&str, &str)]) -> Output {
        let output = self.run(args, vars);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        output
    }
    fn config(&self, provider: &str) -> PathBuf {
        self.home().join(match provider {
            "codex" => ".codex/hooks.json",
            "claude" => ".claude/settings.json",
            _ => ".gemini/config/hooks.json",
        })
    }
}
fn command_from(doc: &Value, provider: &str) -> String {
    if provider == "agy" {
        doc["agy-token-tracker"]["Stop"][0]["command"]
            .as_str()
            .unwrap()
            .into()
    } else {
        doc["hooks"]["Stop"][0]["hooks"][0]["command"]
            .as_str()
            .unwrap()
            .into()
    }
}
#[test]
fn empty_overrides_fall_back_and_explicit_flags_win() {
    let vars = [
        ("AI_USAGE_DB_PATH", ""),
        ("CODEX_HOME", ""),
        ("CLAUDE_CONFIG_DIR", ""),
        ("CLAUDE_DIR", ""),
        ("GEMINI_HOME", ""),
    ];
    for provider in ["codex", "claude", "agy"] {
        let f = Fixture::new();
        f.call(&[provider], &vars);
        let doc: Value = serde_json::from_slice(&fs::read(f.config(provider)).unwrap()).unwrap();
        let cmd = command_from(&doc, provider);
        assert!(
            cmd.contains(
                f.home()
                    .join(".local/share/ai-usage/usage.db")
                    .to_str()
                    .unwrap()
            ),
            "{cmd}"
        );
        let config_path = f.home().join("custom/home");
        let db = f.home().join("other/db");
        let flag = match provider {
            "codex" => "--codex-home",
            "claude" => "--claude-home",
            _ => "--gemini-home",
        };
        f.call(
            &[
                provider,
                flag,
                config_path.to_str().unwrap(),
                "--db",
                db.to_str().unwrap(),
            ],
            &vars,
        );
        let file = config_path.join(match provider {
            "codex" => "hooks.json",
            "claude" => "settings.json",
            _ => "config/hooks.json",
        });
        let value: Value = serde_json::from_slice(&fs::read(file).unwrap()).unwrap();
        assert!(command_from(&value, provider).contains(db.to_str().unwrap()));
    }
}
#[test]
fn claude_dir_fallback_and_tilde_database_follow_runtime() {
    let f = Fixture::new();
    let custom = f.home().join("claude-custom");
    f.call(
        &["claude"],
        &[
            ("CLAUDE_CONFIG_DIR", ""),
            ("CLAUDE_DIR", custom.to_str().unwrap()),
            ("AI_USAGE_DB_PATH", "~/private/history.db"),
        ],
    );
    let doc: Value =
        serde_json::from_slice(&fs::read(custom.join("settings.json")).unwrap()).unwrap();
    assert!(
        command_from(&doc, "claude")
            .contains(f.home().join("private/history.db").to_str().unwrap())
    );
}

#[test]
fn claude_config_dir_has_priority_and_empty_flags_fail_closed() {
    let f = Fixture::new();
    let primary = f.home().join("primary");
    let secondary = f.home().join("secondary");
    let env = [
        ("CLAUDE_CONFIG_DIR", primary.to_str().unwrap()),
        ("CLAUDE_DIR", secondary.to_str().unwrap()),
    ];
    f.call(&["claude"], &env);
    assert!(primary.join("settings.json").is_file());
    assert!(!secondary.exists());
    let before = fs::read(primary.join("settings.json")).unwrap();
    for args in [["claude", "--claude-home", ""], ["claude", "--db", ""]] {
        assert!(!f.run(&args, &env).status.success());
        assert_eq!(fs::read(primary.join("settings.json")).unwrap(), before);
    }
}
#[test]
#[cfg(unix)]
fn custom_interpreter_migration_and_uninstall_preserve_unrelated_handlers() {
    let f = Fixture::new();
    let codex = f.home().join(".codex");
    fs::create_dir_all(&codex).unwrap();
    let launcher = codex.join("usage-publisher/launch.py");
    let db = f.home().join("usage.db");
    let runtime = interpreter(&f);
    let old = format!(
        "PYTHONDONTWRITEBYTECODE=1 {} {} --db {} --deadline-seconds 25",
        runtime.display(),
        launcher.display(),
        db.display()
    );
    let invalid = format!(
        "PYTHONDONTWRITEBYTECODE=1 /bin/echo {} --db {} --deadline-seconds 25",
        launcher.display(),
        db.display()
    );
    let before = json!({"hooks":{"Stop":[{"hooks":[{"type":"command","command":old},{"type":"command","command":old,"timeout":2},{"type":"command","command":invalid}]}]}});
    let path = codex.join("hooks.json");
    fs::write(&path, serde_json::to_vec(&before).unwrap()).unwrap();
    let dry = f.call(&["codex", "--dry-run"], &[]);
    let preview: Value = serde_json::from_slice(&dry.stdout).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&fs::read(&path).unwrap()).unwrap(),
        before
    );
    let visible = preview["Stop"].to_string();
    assert_eq!(visible.matches("custom-runtime").count(), 1);
    assert!(visible.contains("\"timeout\":2"));
    assert!(visible.contains("/bin/echo"));
    f.call(&["codex"], &[]);
    let changed = fs::read(&path).unwrap();
    let doc: Value = serde_json::from_slice(&changed).unwrap();
    assert_eq!(doc.to_string().matches("custom-runtime").count(), 1);
    assert!(doc.to_string().contains("\"timeout\":2"));
    assert!(doc.to_string().contains("/bin/echo"));
    f.call(&["codex"], &[]);
    assert_eq!(fs::read(&path).unwrap(), changed);
    f.call(&["codex", "--uninstall"], &[]);
    let after: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert!(after.to_string().contains("/bin/echo"));
    assert!(!after.to_string().contains("codex-hook"));
    // Also exercise direct uninstall of a pre-upgrade hook.
    fs::write(&path, serde_json::to_vec(&before).unwrap()).unwrap();
    f.call(&["codex", "--uninstall"], &[]);
    let after: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(after.to_string().matches("custom-runtime").count(), 1);
    assert!(after.to_string().contains("\"timeout\":2"));
    assert!(after.to_string().contains("/bin/echo"));
}

#[test]
#[cfg(unix)]
fn custom_claude_interpreter_is_removed_without_touching_other_handlers() {
    let f = Fixture::new();
    let base = f.home().join(".claude");
    fs::create_dir_all(&base).unwrap();
    let path = base.join("settings.json");
    let runtime = interpreter(&f);
    let script = base.join(format!(
        "usage-publisher/releases/{}/scripts/claude_usage_writer.py",
        "a".repeat(64)
    ));
    let command = format!(
        "PYTHONDONTWRITEBYTECODE=1 {} {} --db /tmp/usage.db",
        runtime.display(),
        script.display()
    );
    let other = format!(
        "PYTHONDONTWRITEBYTECODE=1 /usr/bin/echo {} --db /tmp/usage.db --extra",
        script.display()
    );
    let original = json!({"extra":"keep", "hooks":{"Stop":[{"hooks":[{"type":"command","command":command}, {"type":"command","command":other}]}]}});
    fs::write(&path, serde_json::to_vec(&original).unwrap()).unwrap();
    let dry = f.call(&["claude", "--uninstall", "--dry-run"], &[]);
    let preview: Value = serde_json::from_slice(&dry.stdout).unwrap();
    assert!(!preview.to_string().contains("custom-runtime"));
    assert!(preview.to_string().contains("--extra"));
    assert_eq!(
        serde_json::from_slice::<Value>(&fs::read(&path).unwrap()).unwrap(),
        original
    );
    f.call(&["claude", "--uninstall"], &[]);
    let after: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(after["extra"], "keep");
    assert!(!after.to_string().contains("custom-runtime"));
    assert!(after.to_string().contains("--extra"));
}

#[test]
#[cfg(unix)]
fn agy_uninstall_removes_managed_legacy_hook_only() {
    let f = Fixture::new();
    let base = f.home().join(".gemini");
    fs::create_dir_all(base.join("config")).unwrap();
    let path = base.join("config/hooks.json");
    let runtime = interpreter(&f);
    let script = base.join(format!(
        "usage-publisher/releases/{}/scripts/agy_usage_writer.py",
        "a".repeat(64)
    ));
    let command = format!(
        "PYTHONDONTWRITEBYTECODE=1 {} {} --db /tmp/usage.db --gemini-home {}",
        runtime.display(),
        script.display(),
        base.display()
    );
    let other = format!(
        "PYTHONDONTWRITEBYTECODE=1 /bin/echo {} --db /tmp/usage.db --gemini-home {}",
        script.display(),
        base.display()
    );
    let original = json!({"agy-token-tracker":{"enabled":true,"Stop":[{"type":"command","command":command},{"command":other}]},"other-entry":{"enabled":true,"Stop":[{"command":"echo keep"}]}});
    fs::write(&path, serde_json::to_vec(&original).unwrap()).unwrap();
    f.call(&["agy", "--uninstall"], &[]);
    let after: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert!(!after.to_string().contains("custom-runtime"));
    assert!(after.to_string().contains("/bin/echo"));
    assert_eq!(after["other-entry"], original["other-entry"]);
}
