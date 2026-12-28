//! Cache validation for automatic polls against an isolated store.
mod common;
use common::Server;
use serde_json::Value;
use std::fs;

#[test]
fn first_stale_poll_reports_a_corrupted_database() {
    let server = Server::new();
    drop(server.seed());
    let url = "/api/usage?time_range=all&view=summary";
    let (status, headers, _) = server.fetch(url, "");
    assert_eq!(status, 200);
    let etag = headers
        .lines()
        .find_map(|line| line.strip_prefix("etag: "))
        .unwrap();
    let (unchanged, _, _) = server.fetch(
        &format!("{url}&allow_stale=true"),
        &format!("If-None-Match: {etag}\r\n"),
    );
    assert_eq!(unchanged, 304);
    fs::write(server.root.path().join("usage.db"), b"unreadable store").unwrap();
    let (status, _, body) = server.fetch(
        &format!("{url}&allow_stale=true"),
        &format!("If-None-Match: {etag}\r\n"),
    );
    assert_eq!(status, 200, "first poll must report the store failure");
    let usage: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(usage["store"]["readable"], false);
    assert!(
        usage["store"]["error"]
            .as_str()
            .is_some_and(|s| !s.is_empty())
    );
}

#[cfg(unix)]
#[test]
fn first_stale_poll_reports_lost_database_read_permission_and_recovers() {
    use std::os::unix::fs::PermissionsExt;

    let server = Server::new();
    drop(server.seed());
    let url = "/api/usage?time_range=all&view=summary";
    let (_, headers, _) = server.fetch(url, "");
    let etag = headers
        .lines()
        .find_map(|line| line.strip_prefix("etag: "))
        .unwrap();
    let path = server.root.path().join("usage.db");
    let previous = fs::metadata(&path).unwrap().permissions();
    fs::set_permissions(&path, fs::Permissions::from_mode(0)).unwrap();
    // Privileged processes can bypass file permissions, so this fixture only
    // exercises access denial where the current process is subject to it.
    if fs::File::open(&path).is_ok() {
        fs::set_permissions(&path, previous).unwrap();
        return;
    }
    let (status, _, body) = server.fetch(
        &format!("{url}&allow_stale=true"),
        &format!("If-None-Match: {etag}\r\n"),
    );
    fs::set_permissions(&path, previous).unwrap();
    assert_eq!(status, 200);
    let usage: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(usage["store"]["readable"], false);
    assert_eq!(server.json(url)["summary"]["total_tokens"], 120);
}
