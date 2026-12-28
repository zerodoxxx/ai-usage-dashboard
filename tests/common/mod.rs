//! Exercise the shipped executable over loopback, in a private home and SQLite database.
use rusqlite::Connection;
use serde_json::Value;
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    process::{Child, Command, Stdio},
    time::Duration,
};
pub struct Server {
    child: Child,
    port: u16,
    pub root: tempfile::TempDir,
}
impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
impl Server {
    pub fn new() -> Self {
        Self::with_env(&[])
    }
    pub fn with_env(env: &[(&str, &str)]) -> Self {
        let root = tempfile::tempdir().unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
            .env_clear()
            .env("HOME", root.path())
            .env("AI_USAGE_DB_PATH", root.path().join("usage.db"))
            .env("AI_USAGE_TIMEZONE", "UTC")
            .env("AI_USAGE_PREWARM", "0")
            .env("AI_USAGE_T3_SYNC", "0")
            .env("AI_USAGE_OFFLINE", "1")
            .envs(env.iter().copied())
            .args(["--no-browser", "--port", "0"])
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut announcement = String::new();
        BufReader::new(child.stdout.take().unwrap())
            .read_line(&mut announcement)
            .unwrap();
        let port = announcement
            .trim()
            .strip_prefix("http://127.0.0.1:")
            .expect("server announces the bound URL")
            .parse()
            .unwrap();
        Self { child, port, root }
    }
    pub fn seed(&self) -> Connection {
        let db = Connection::open(self.root.path().join("usage.db")).unwrap();
        db.execute_batch(include_str!("../../native/writer/schema.sql"))
            .unwrap();
        db.execute_batch("PRAGMA journal_mode=WAL;
      INSERT INTO sessions (session_id,timestamp,date,model,title,provider,cache_write_mode,input_tokens,cached_input_tokens,output_tokens,total_tokens,call_count,updated_at,activity_at,metadata_json)
       VALUES ('codex:thread',strftime('%Y-%m-%dT%H:%M:%S+00:00','now'),date('now'),'gpt-5.5','My test','codex','additive',100,50,20,120,1,datetime('now'),strftime('%Y-%m-%dT%H:%M:%S+00:00','now'),'{\"token_source\":\"reported\"}');
      INSERT INTO token_events(session_id,step_index,timestamp,model,provider,cache_write_mode,input_tokens,cached_input_tokens,output_tokens,total_tokens,event_id)
       SELECT session_id,0,timestamp,model,provider,cache_write_mode,input_tokens,cached_input_tokens,output_tokens,total_tokens,'resp_unit' FROM sessions;").unwrap();
        db
    }
    pub fn fetch(&self, path: &str, headers: &str) -> (u16, String, String) {
        let mut s = TcpStream::connect(("127.0.0.1", self.port)).unwrap();
        s.set_read_timeout(Some(Duration::from_secs(15))).unwrap();
        write!(
            s,
            "GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n{headers}\r\n"
        )
        .unwrap();
        let mut response = String::new();
        s.read_to_string(&mut response).unwrap();
        let (head, body) = response.split_once("\r\n\r\n").unwrap();
        let status = head.split_whitespace().nth(1).unwrap().parse().unwrap();
        (status, head.to_ascii_lowercase(), body.into())
    }
    pub fn json(&self, path: &str) -> Value {
        let (status, _, body) = self.fetch(path, "");
        assert_eq!(status, 200, "{path} {body}");
        serde_json::from_str(&body).unwrap()
    }
}
