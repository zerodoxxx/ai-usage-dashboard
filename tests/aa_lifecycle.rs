//! Exercise catalog retry state across temporary analytics-worker exits.
#![cfg(unix)]
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    os::unix::fs::PermissionsExt,
    path::Path,
    process::{Child, Command, Stdio},
    time::Duration,
};
struct Server {
    child: Child,
    port: u16,
}
impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
impl Server {
    fn new(root: &Path) -> Self {
        let mut child = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
            .env_clear()
            .env("HOME", root)
            .env(
                "PATH",
                format!("{}:/usr/bin:/bin", root.join("bin").display()),
            )
            .env("AI_USAGE_DB_PATH", root.join("absent.db"))
            .env("AI_USAGE_TIMEZONE", "UTC")
            .env("AI_USAGE_PREWARM", "0")
            .env("AI_USAGE_T3_SYNC", "0")
            .env("AA_TEST_CALLS", root.join("calls"))
            .args(["--no-browser", "--port", "0"])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let mut announcement = String::new();
        BufReader::new(child.stdout.take().unwrap())
            .read_line(&mut announcement)
            .unwrap();
        let port = announcement
            .trim()
            .strip_prefix("http://127.0.0.1:")
            .unwrap()
            .parse()
            .unwrap();
        Self { child, port }
    }
    fn request(&self, url: &str) -> (u16, serde_json::Value) {
        let mut stream = TcpStream::connect(("127.0.0.1", self.port)).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(15)))
            .unwrap();
        write!(
            stream,
            "GET {url} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        let (head, body) = reply.split_once("\r\n\r\n").unwrap();
        (
            head.split_whitespace().nth(1).unwrap().parse().unwrap(),
            serde_json::from_str(body).unwrap(),
        )
    }
    fn kill_worker(&self) {
        let output = Command::new("ps")
            .args(["-axo", "pid=,ppid=,args="])
            .output()
            .unwrap();
        let parent = self.child.id();
        let children: Vec<_> = String::from_utf8(output.stdout)
            .unwrap()
            .lines()
            .filter_map(|line| {
                let mut parts = line.split_whitespace();
                let pid: u32 = parts.next()?.parse().ok()?;
                let ppid: u32 = parts.next()?.parse().ok()?;
                let command = parts.collect::<Vec<_>>().join(" ");
                (ppid == parent && command.ends_with("__analytics")).then_some(pid)
            })
            .collect();
        assert_eq!(children.len(), 1);
        assert!(
            Command::new("kill")
                .args(["-KILL", &children[0].to_string()])
                .status()
                .unwrap()
                .success()
        );
    }
}
#[test]
fn rate_limit_survives_an_analytics_worker_exit() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    fs::create_dir_all(root.join("bin")).unwrap();
    fs::create_dir_all(root.join(".config/ai-usage-dashboard")).unwrap();
    fs::write(
        root.join(".config/ai-usage-dashboard/artificial-analysis.key"),
        "test-key",
    )
    .unwrap();
    let curl = root.join("bin/curl");
    fs::write(
        &curl,
        r#"#!/bin/sh
case "$*" in
  *artificialanalysis.ai*)
    /bin/cat >/dev/null
    printf 'call\n' >> "$AA_TEST_CALLS"
    printf '{}\n429\napplication/json\n120'
    ;;
  *) exit 1 ;;
esac
"#,
    )
    .unwrap();
    fs::set_permissions(&curl, fs::Permissions::from_mode(0o700)).unwrap();
    let server = Server::new(root);
    let path = "/api/routing-simulation?time_range=month";
    let (status, first) = server.request(path);
    assert_eq!(status, 200);
    assert_eq!(first["benchmark"]["status"], "rate_limited");
    assert_eq!(
        fs::read_to_string(root.join("calls"))
            .unwrap()
            .lines()
            .count(),
        1
    );
    server.kill_worker();
    // The first request after a crashed worker reports an error and discards the broken pipe.
    let _ = server.request(path);
    let (status, second) = server.request(path);
    assert_eq!(status, 200);
    assert_eq!(second["benchmark"]["status"], "rate_limited");
    assert_eq!(
        fs::read_to_string(root.join("calls"))
            .unwrap()
            .lines()
            .count(),
        1
    );
    // Replacing the key permits a fresh upstream attempt immediately.
    fs::write(
        root.join(".config/ai-usage-dashboard/artificial-analysis.key"),
        "another-key",
    )
    .unwrap();
    let (status, changed_key) = server.request(path);
    assert_eq!(status, 200);
    assert_eq!(changed_key["benchmark"]["status"], "rate_limited");
    assert_eq!(
        fs::read_to_string(root.join("calls"))
            .unwrap()
            .lines()
            .count(),
        2
    );
}

#[test]
fn capability_queries_do_not_request_the_legacy_catalog() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    fs::create_dir_all(root.join("bin")).unwrap();
    fs::create_dir_all(root.join(".config/ai-usage-dashboard")).unwrap();
    fs::write(
        root.join(".config/ai-usage-dashboard/artificial-analysis.key"),
        "test-key",
    )
    .unwrap();
    let curl = root.join("bin/curl");
    fs::write(
        &curl,
        "#!/bin/sh\nprintf 'call\\n' >> \"$AA_TEST_CALLS\"\nexit 1\n",
    )
    .unwrap();
    fs::set_permissions(&curl, fs::Permissions::from_mode(0o700)).unwrap();
    let server = Server::new(root);
    assert_eq!(
        server
            .request("/api/routing-simulation?time_range=month&capability=true")
            .0,
        200
    );
    assert_eq!(server.request("/api/routing-simulation?time_range=month&capability=true&source_model=a&destination_model=b").0, 200);
    assert!(!root.join("calls").exists());
}

#[test]
fn stale_catalog_refresh_finishes_after_worker_exits() {
    use std::sync::mpsc;
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    fs::create_dir_all(root.join("bin")).unwrap();
    fs::create_dir_all(root.join(".config/ai-usage-dashboard")).unwrap();
    fs::create_dir_all(root.join(".cache/ai-usage-dashboard")).unwrap();
    fs::write(
        root.join(".config/ai-usage-dashboard/artificial-analysis.key"),
        "test-key",
    )
    .unwrap();
    fs::write(root.join(".cache/ai-usage-dashboard/aa-task-costs.json"),
        r#"{"schema_version":1,"version":"4.1","fetched_at":1,"rows":[{"name":"X","slug":"x","cost_per_task":1}]}"#).unwrap();
    let curl = root.join("bin/curl");
    fs::write(&curl, r#"#!/bin/sh
case "$*" in
  *artificialanalysis.ai*)
    /bin/cat >/dev/null
    printf s > "$HOME/started"
    /bin/cat "$HOME/gate" >/dev/null
    printf '{"intelligence_index_version":"4.2","data":[{"name":"X","slug":"x","artificial_analysis_intelligence_index_cost":{"cost_per_task":{"total_cost":2}}}],"pagination":{"page":1,"total_pages":1,"has_more":false}}
200
application/json
'
    ;;
  *) exit 1 ;;
esac
"#).unwrap();
    fs::set_permissions(&curl, fs::Permissions::from_mode(0o700)).unwrap();
    for name in ["started", "gate"] {
        assert!(
            Command::new("mkfifo")
                .arg(root.join(name))
                .status()
                .unwrap()
                .success()
        );
    }
    let (signal, wait) = mpsc::channel();
    let started = root.join("started");
    let reader = std::thread::spawn(move || {
        let mut f = fs::File::open(started).unwrap();
        let mut byte = [0];
        f.read_exact(&mut byte).unwrap();
        signal.send(byte[0]).unwrap();
    });
    let server = Server::new(root);
    let path = "/api/routing-simulation?time_range=month";
    let (status, stale) = server.request(path);
    assert_eq!(status, 200);
    assert_eq!(stale["benchmark"]["status"], "stale");
    assert_eq!(wait.recv_timeout(Duration::from_secs(3)).unwrap(), b's');
    reader.join().unwrap();
    server.kill_worker();
    // Release the fake upstream response only after the analytics worker exits.
    let mut gate = fs::OpenOptions::new()
        .write(true)
        .open(root.join("gate"))
        .unwrap();
    gate.write_all(b"go").unwrap();
    drop(gate);
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        let (code, response) = server.request(path);
        if code == 200 && response["benchmark"]["status"] == "fresh" {
            assert_eq!(response["benchmark"]["version"], "4.2");
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "background refresh did not complete"
        );
        std::thread::yield_now();
    }
}
