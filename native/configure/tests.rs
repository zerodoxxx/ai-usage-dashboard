use super::*;
use std::os::unix::fs::{PermissionsExt, symlink};

#[test]
fn private_atomic_key_file_and_replacement() {
    let dir = tempfile::tempdir().unwrap();
    save(dir.path(), "first-key").unwrap();
    let destination = dir
        .path()
        .join(".config/ai-usage-dashboard/artificial-analysis.key");
    assert_eq!(std::fs::read_to_string(&destination).unwrap(), "first-key");
    assert_eq!(
        destination.metadata().unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(
        destination
            .parent()
            .unwrap()
            .metadata()
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o700
    );
    save(dir.path(), "new-key").unwrap();
    assert_eq!(std::fs::read_to_string(&destination).unwrap(), "new-key");
}

#[test]
fn symlinked_directories_are_refused_and_keys_cannot_escape() {
    let dir = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    symlink(outside.path(), dir.path().join(".config")).unwrap();
    assert!(save(dir.path(), "secret").is_err());
    assert!(!outside.path().join("ai-usage-dashboard").exists());
}

#[test]
fn invalid_keys_are_rejected_before_any_file_is_created() {
    for input in [
        "",
        "  ",
        "a b",
        "line\nfeed",
        "nul\0byte",
        "héllo",
        "DEL\x7f",
    ] {
        let dir = tempfile::tempdir().unwrap();
        assert!(save(dir.path(), input).is_err(), "{input:?}");
        assert!(!dir.path().join(".config").exists());
    }
}

#[test]
fn key_destination_symlink_is_replaced_without_writing_through_it() {
    let dir = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    let external = outside.path().join("external");
    std::fs::write(&external, "original").unwrap();
    let config = dir.path().join(".config/ai-usage-dashboard");
    std::fs::create_dir_all(&config).unwrap();
    symlink(&external, config.join("artificial-analysis.key")).unwrap();
    save(dir.path(), "secret").unwrap();
    assert_eq!(std::fs::read_to_string(external).unwrap(), "original");
    assert_eq!(
        std::fs::read_to_string(config.join("artificial-analysis.key")).unwrap(),
        "secret"
    );
}

#[test]
fn app_directory_symlink_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    std::fs::create_dir(dir.path().join(".config")).unwrap();
    symlink(
        outside.path(),
        dir.path().join(".config/ai-usage-dashboard"),
    )
    .unwrap();
    assert!(save(dir.path(), "secret").is_err());
    assert!(!outside.path().join("artificial-analysis.key").exists());
}
