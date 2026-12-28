//! Exercise installed frozen hook binaries using isolated configuration and history.
use rusqlite::{Connection, types::ValueRef};
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::{Command, Output, Stdio},
};

struct Fixture {
    root: tempfile::TempDir,
    home: PathBuf,
    db: PathBuf,
    binary: PathBuf,
}
impl Fixture {
    fn new() -> Self {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("isolated home with ' spaces");
        fs::create_dir_all(&home).unwrap();
        let db = root.path().join("history with spaces.db");
        Self {
            binary: PathBuf::from(env!("CARGO_BIN_EXE_ai-usage-dashboard")),
            home,
            db,
            root,
        }
    }
    fn command(&self) -> Command {
        let mut c = Command::new(&self.binary);
        self.env(&mut c);
        c
    }
    fn env(&self, c: &mut Command) {
        c.env_clear()
            .env("HOME", &self.home)
            .env("PATH", "/usr/bin:/bin")
            .env("CODEX_HOME", self.home.join(".codex"))
            .env("CLAUDE_CONFIG_DIR", self.home.join(".claude"))
            .env("GEMINI_HOME", self.home.join(".gemini"))
            .env("XDG_CACHE_HOME", self.home.join("cache"))
            .env("AI_USAGE_DB_PATH", &self.db)
            .env("AI_USAGE_TIMEZONE", "UTC")
            .env("AI_USAGE_OFFLINE", "1")
            .env("T3CODE_HOME", self.home.join(".t3"));
    }
    fn install(&self, provider: &str, flag: &str, dir: &Path, config: &str) -> Value {
        let args = [
            "install-hooks",
            provider,
            flag,
            dir.to_str().unwrap(),
            "--db",
            self.db.to_str().unwrap(),
        ];
        let dry = self.command().args(args).arg("--dry-run").output().unwrap();
        assert!(
            dry.status.success(),
            "dry run failed: {}",
            String::from_utf8_lossy(&dry.stderr)
        );
        assert!(!dir.exists());
        let first = self.command().args(args).output().unwrap();
        assert!(
            first.status.success(),
            "install failed: {}",
            String::from_utf8_lossy(&first.stderr)
        );
        let settings = dir.join(config);
        let before = fs::read(&settings).unwrap();
        let second = self.command().args(args).output().unwrap();
        assert!(second.status.success());
        assert_eq!(
            before,
            fs::read(&settings).unwrap(),
            "second install must not rewrite hooks"
        );
        serde_json::from_slice(&before).unwrap()
    }
    fn invoke(&self, command: &str, input: &Value) -> Output {
        let mut process = Command::new("/bin/sh");
        self.env(&mut process);
        let mut child = process
            .arg("-c")
            .arg(command)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(input.to_string().as_bytes())
            .unwrap();
        child.wait_with_output().unwrap()
    }
    fn assert_snapshot(&self, provider: &str, expected: i64) {
        assert!(self.db.exists(), "hook did not create the database");
        let db = Connection::open(&self.db).unwrap();
        let (sessions, tokens): (i64, i64) = db
            .query_row(
                "SELECT COUNT(*),COALESCE(SUM(total_tokens),0) FROM sessions WHERE provider=?",
                [provider],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!((sessions, tokens), (1, expected));
        let events: i64 = db
            .query_row(
                "SELECT COUNT(*) FROM token_events WHERE provider=?",
                [provider],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(events, 1);
        // Scan all persisted text and blobs, including metadata and titles.
        for table in ["sessions", "token_events"] {
            let mut statement = db.prepare(&format!("SELECT * FROM {table}")).unwrap();
            let columns = statement.column_count();
            let mut rows = statement.query([]).unwrap();
            while let Some(row) = rows.next().unwrap() {
                for i in 0..columns {
                    let bytes = match row.get_ref(i).unwrap() {
                        ValueRef::Text(v) | ValueRef::Blob(v) => v,
                        _ => continue,
                    };
                    assert!(
                        !bytes
                            .windows(b"PRIVATE-HOOK-CONTENT".len())
                            .any(|w| w == b"PRIVATE-HOOK-CONTENT"),
                        "private transcript content persisted"
                    );
                }
            }
        }
    }
}
fn write_records(path: &Path, records: &[Value]) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let content = records
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\n")
        + "\n";
    fs::write(path, content).unwrap();
}
fn verify_replay(
    f: &Fixture,
    cmd: &str,
    payload: &Value,
    provider: &str,
    total: i64,
    stdout: &str,
) {
    for _ in 0..2 {
        let result = f.invoke(cmd, payload);
        assert!(
            result.status.success(),
            "hook failed: {}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert_eq!(String::from_utf8_lossy(&result.stdout).trim(), stdout);
        assert!(
            !String::from_utf8_lossy(&result.stderr).contains("PRIVATE-HOOK-CONTENT"),
            "hook leaked private transcript content to stderr"
        );
        f.assert_snapshot(provider, total);
    }
}
#[test]
fn codex_preserves_quoted_epoch_seconds_and_milliseconds() {
    check_capture_times(
        "codex",
        &[
            ("1727690400", "2024-09-30T10:00:00+00:00"),
            ("1727690400123", "2024-09-30T10:00:00.123000+00:00"),
        ],
    );
}

const MONTH_BOUNDARY: &[(&str, &str)] = &[
    ("2024-09-30T22:00:00", "2024-09-30T16:30:00+00:00"),
    ("2024-09-30T22:00:00+05:30", "2024-09-30T16:30:00+00:00"),
    ("2024-09-30T22:00:00Z", "2024-09-30T22:00:00+00:00"),
];

#[test]
fn codex_localizes_only_offset_free_timestamps() {
    check_capture_times("codex", MONTH_BOUNDARY);
}

#[test]
fn claude_localizes_only_offset_free_timestamps() {
    check_capture_times("claude", MONTH_BOUNDARY);
}

fn check_capture_times(provider: &str, cases: &[(&str, &str)]) {
    let f = Fixture::new();
    let transcript = f.root.path().join("unit.jsonl");
    let config = match provider {
        "codex" => f.install(
            "codex",
            "--codex-home",
            &f.home.join(".codex"),
            "hooks.json",
        ),
        "claude" => f.install(
            "claude",
            "--claude-home",
            &f.home.join(".claude"),
            "settings.json",
        ),
        _ => unreachable!(),
    };
    let command = config["hooks"]["Stop"][0]["hooks"][0]["command"]
        .as_str()
        .unwrap();
    let records = cases.iter().enumerate().map(|(i, (ts, _))| {
        let id = format!("resp_{i}");
        if provider == "codex" {
            json!({"type":"token_usage_record","timestamp":ts,
                "payload":{"thread_id":"unit","model":"gpt-5.5","response_id":id,"usage":{"input_tokens":100,"output_tokens":20}}})
        } else {
            json!({"type":"assistant","sessionId":"unit","timestamp":ts,
                "message":{"id":id,"model":"claude-sonnet-4-5","usage":{"input_tokens":100,"output_tokens":20}}})
        }
    }).collect::<Vec<_>>();
    write_records(&transcript, &records);
    let result = f.invoke(
        &format!("AI_USAGE_TIMEZONE=Asia/Kolkata {command}"),
        &json!({"hook_event_name":"Stop","session_id":"unit","transcript_path":transcript}),
    );
    assert!(
        result.status.success() && f.db.exists(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let db = Connection::open(&f.db).unwrap();
    for (i, (source, expected)) in cases.iter().enumerate() {
        let (stored, missing): (String, bool) = db
            .query_row(
                "SELECT timestamp,timestamp_missing FROM token_events WHERE event_id=?",
                [format!("resp_{i}")],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert!(!missing, "{source} was discarded");
        assert_eq!(&stored, expected, "{source}");
    }
}

#[test]
fn installed_codex_hook_writes_and_replays_without_leaking_transcript() {
    let f = Fixture::new();
    let codex = f.home.join(".codex");
    let transcript = f.root.path().join("codex transcript.jsonl");
    write_records(
        &transcript,
        &[
            json!({"type":"session_meta","timestamp":"2026-12-01T00:00:00Z","payload":{"id":"thread-one"}}),
            json!({"type":"turn_context","timestamp":"2026-12-01T00:00:01Z","payload":{"turn_id":"turn-one","model":"gpt-5.4"}}),
            json!({"type":"response_item","timestamp":"2026-12-01T00:00:02Z","payload":{"type":"message","role":"user","content":"PRIVATE-HOOK-CONTENT"}}),
            json!({"type":"token_usage_record","timestamp":"2026-12-01T00:00:03Z","payload":{"thread_id":"thread-one","turn_id":"turn-one","response_id":"resp-one","usage":{"input_tokens":100,"cached_input_tokens":20,"output_tokens":10}}}),
        ],
    );
    let d = f.install("codex", "--codex-home", &codex, "hooks.json");
    let h = &d["hooks"]["Stop"][0]["hooks"][0];
    assert_eq!(h["async"], false);
    let cmd = h["command"].as_str().unwrap();
    verify_replay(
        &f,
        cmd,
        &json!({"hook_event_name":"Stop","session_id":"thread-one","transcript_path":transcript}),
        "codex",
        110,
        "{}",
    );
}
#[test]
fn installed_claude_hook_writes_and_replays_without_leaking_transcript() {
    let f = Fixture::new();
    let home = f.home.join(".claude");
    let transcript = f.root.path().join("project/session-one.jsonl");
    write_records(
        &transcript,
        &[
            json!({"type":"assistant","sessionId":"session-one","timestamp":"2026-12-01T00:00:03Z","message":{"id":"msg-one","role":"assistant","model":"claude-sonnet-4-5","stop_reason":"end_turn","content":[{"type":"text","text":"PRIVATE-HOOK-CONTENT"}],"usage":{"input_tokens":10,"cache_read_input_tokens":100,"cache_creation_input_tokens":20,"output_tokens":5}}}),
        ],
    );
    let d = f.install("claude", "--claude-home", &home, "settings.json");
    let h = &d["hooks"]["Stop"][0]["hooks"][0];
    assert_eq!(h["async"], true);
    let cmd = h["command"].as_str().unwrap();
    verify_replay(
        &f,
        cmd,
        &json!({"hook_event_name":"Stop","transcript_path":transcript}),
        "claude-code",
        135,
        "",
    );
}
#[test]
fn installed_agy_hook_writes_and_replays_without_leaking_transcript() {
    let f = Fixture::new();
    let home = f.home.join(".gemini");
    let transcript = home.join("antigravity-cli/brain/a/transcript.jsonl");
    write_records(
        &transcript,
        &[
            json!({"type":"PLANNER_RESPONSE","created_at":"2026-10-01T00:00:00Z","input_tokens":10,"cache_read_tokens":2,"output_tokens":3,"content":"PRIVATE-HOOK-CONTENT"}),
        ],
    );
    // Existing home is needed to host the synthetic transcript.
    let args = [
        "install-hooks",
        "agy",
        "--gemini-home",
        home.to_str().unwrap(),
        "--db",
        f.db.to_str().unwrap(),
    ];
    let install = f.command().args(args).output().unwrap();
    assert!(
        install.status.success(),
        "{}",
        String::from_utf8_lossy(&install.stderr)
    );
    let config = home.join("config/hooks.json");
    let before = fs::read(&config).unwrap();
    assert!(f.command().args(args).output().unwrap().status.success());
    assert_eq!(before, fs::read(&config).unwrap());
    let d: Value = serde_json::from_slice(&before).unwrap();
    let cmd = d["agy-token-tracker"]["Stop"][0]["command"]
        .as_str()
        .unwrap();
    verify_replay(
        &f,
        cmd,
        &json!({"conversationId":"a"}),
        "antigravity",
        15,
        "{}",
    );
}

#[test]
fn t3_history_can_be_imported_without_starting_the_server() {
    let f = Fixture::new();
    let state = f.root.path().join("custom state");
    let conversations = state.join("providers/antigravity/profile/antigravity-acp/conversations");
    fs::create_dir_all(&conversations).unwrap();
    let source = Connection::open(conversations.join("example.db")).unwrap();
    source.execute_batch("CREATE TABLE steps(idx INTEGER, step_type INTEGER, metadata BLOB);
        INSERT INTO steps VALUES(5,15,X'0a02083c');
        CREATE TABLE gen_metadata(idx INTEGER, data BLOB);
        INSERT INTO gen_metadata VALUES(1,X'0a19220810142806182848325a020801620208029a01046d6f646c120105');").unwrap();
    drop(source);
    for _ in 0..2 {
        let result = f
            .command()
            .args(["import-t3", "--t3-state-dir"])
            .arg(&state)
            .arg("--db")
            .arg(&f.db)
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let db = Connection::open(&f.db).unwrap();
        let captured: (i64, i64) = db
            .query_row(
                "SELECT count(*),sum(total_tokens) FROM token_events WHERE provider='antigravity'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(captured, (1, 66));
    }
}
