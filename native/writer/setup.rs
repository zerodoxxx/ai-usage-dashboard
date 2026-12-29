//! Setup validates the Python store before enabling any new writers. Snapshot
//! existing data with SQLite itself so committed WAL pages are included.
use super::*;
use rusqlite::{MAIN_DB, backup::NO_PROGRESS};
use std::{
    fs,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

fn present(path: &Path) -> std::io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}

fn sidecars(path: &Path) -> [PathBuf; 3] {
    ["-wal", "-shm", "-journal"].map(|suffix| {
        let mut name = path.as_os_str().to_owned();
        name.push(suffix);
        name.into()
    })
}

fn check_sidecars(path: &Path) -> DbResult<()> {
    for file in sidecars(path) {
        if present(&file)? {
            return Err(format!(
                "found leftover SQLite file {}. Recover the original database before retrying",
                file.display()
            )
            .into());
        }
    }
    Ok(())
}

struct Temporary {
    path: PathBuf,
    keep: bool,
}

impl Temporary {
    fn reserve(target: &Path, label: &str) -> DbResult<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let name = target.file_name().ok_or("database path has no filename")?;
        let parent = target.parent().unwrap_or(Path::new("."));
        fs::create_dir_all(parent)?;
        for _ in 0..100 {
            let path = parent.join(format!(
                ".{}.{label}-{}-{}",
                name.to_string_lossy(),
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            let mut options = fs::OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            match options.open(&path) {
                Ok(_) => {
                    if let Err(e) = check_sidecars(&path) {
                        let _ = fs::remove_file(&path);
                        return Err(e);
                    }
                    return Ok(Self { path, keep: false });
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e.into()),
            }
        }
        Err("could not reserve a unique snapshot name".into())
    }
}

impl Drop for Temporary {
    fn drop(&mut self) {
        if !self.keep {
            let _ = fs::remove_file(&self.path);
            for file in sidecars(&self.path) {
                let _ = fs::remove_file(file);
            }
        }
    }
}

fn integrity(c: &Connection) -> DbResult<()> {
    let first: String = c.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
    if first != "ok" {
        return Err(format!("database integrity check failed: {first}").into());
    }
    Ok(())
}

type Totals = BTreeMap<(&'static str, String), (i64, i64)>;

fn totals(c: &Connection) -> DbResult<Totals> {
    let mut counts = Totals::new();
    for table in ["sessions", "token_events"] {
        let has_provider: bool = c.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?) WHERE lower(name)='provider')",
            [table],
            |r| r.get(0),
        )?;
        let provider = if has_provider {
            "COALESCE(NULLIF(provider,''),'antigravity')"
        } else {
            "'antigravity'"
        };
        let mut stmt = c.prepare(&format!(
            "SELECT {provider}, COUNT(*), COALESCE(SUM(total_tokens),0) FROM {table} GROUP BY 1"
        ))?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            counts.insert((table, row.get(0)?), (row.get(1)?, row.get(2)?));
        }
    }
    Ok(counts)
}

#[derive(Clone, Copy, PartialEq)]
enum Layout {
    Empty,
    Legacy,
    Shared,
}

fn layout(c: &Connection) -> DbResult<Layout> {
    match c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? {
        0 => {
            let objects: bool = c.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%')",
                [],
                |r| r.get(0),
            )?;
            if !objects {
                return Ok(Layout::Empty);
            }
            legacy::validate(c)?;
            Ok(Layout::Legacy)
        }
        1 => {
            legacy::validate_v1(c)?;
            Ok(Layout::Shared)
        }
        n => Err(format!("unsupported usage database schema version {n}").into()),
    }
}

fn snapshot(source: &Path, dest: &Path) -> DbResult<Totals> {
    let c = Connection::open_with_flags(source, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    c.busy_timeout(Duration::from_secs(2))?;
    c.execute_batch("BEGIN")?;
    let original = layout(&c)?;
    if original == Layout::Empty {
        return Err("cannot copy an empty legacy database".into());
    }
    let expected = totals(&c)?;
    // backup() copies in chunks and returns an error on a busy or locked database.
    c.backup(MAIN_DB, dest, NO_PROGRESS)?;
    let saved = Connection::open(dest)?;
    integrity(&saved)?;
    if layout(&saved)? != original || totals(&saved)? != expected {
        return Err("database snapshot schema, counts or totals do not match source".into());
    }
    saved.pragma_update(None, "journal_mode", "DELETE")?;
    drop(saved);
    fs::File::open(dest)?.sync_all()?;
    Ok(expected)
}

fn publish(path: &Path, source: Option<&Path>) -> DbResult<()> {
    check_sidecars(path)?;
    let staged = Temporary::reserve(path, "setup")?;
    let expected = source.map(|p| snapshot(p, &staged.path)).transpose()?;
    super::ensure_schema(&staged.path)?;
    let c = Connection::open(&staged.path)?;
    c.pragma_update(None, "journal_mode", "WAL")?;
    integrity(&c)?;
    legacy::validate_v1(&c)?;
    if let Some(expected) = expected
        && totals(&c)? != expected
    {
        return Err("upgraded database counts or totals changed".into());
    }
    // Close the last connection to checkpoint WAL before publishing a single file.
    drop(c);
    check_sidecars(&staged.path)?;
    fs::File::open(&staged.path)?.sync_all()?;
    check_sidecars(path)?;
    fs::hard_link(&staged.path, path).map_err(|e| {
        format!(
            "cannot publish database without overwriting {}: {e}",
            path.display()
        )
    })?;
    Ok(())
}

fn prepare(path: &Path, source: Option<&Path>) -> DbResult<()> {
    if !present(path)? {
        return publish(path, source);
    }
    if source.is_some() {
        return Err("shared database already exists, refusing to overwrite".into());
    }
    if !path.is_file() {
        return Err("expected a regular database file".into());
    }
    let read = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    layout(&read)?;
    integrity(&read)?;
    drop(read);
    let mut c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    c.busy_timeout(Duration::from_secs(2))?;
    // Recheck under a reserved write lock. Keep the verified backup on rollback.
    let tx = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let current = layout(&tx)?;
    if current == Layout::Legacy || (current == Layout::Shared && views::stale(&tx)?) {
        let mut backup = Temporary::reserve(path, "backup")?;
        let before = snapshot(path, &backup.path)?;
        backup.keep = true;
        eprintln!("Verified usage database backup: {}", backup.path.display());
        if current == Layout::Legacy {
            legacy::migrate(&tx)?;
            tx.pragma_update(None, "user_version", 1)?;
        } else {
            views::repair(&tx)?;
        }
        if layout(&tx)? != Layout::Shared || totals(&tx)? != before {
            return Err("upgraded database schema, counts or totals failed verification".into());
        }
    }
    tx.commit()?;
    if current == Layout::Empty {
        super::initialize(&mut c, None)?;
    } else if current == Layout::Legacy {
        c.pragma_update(None, "journal_mode", "WAL")?;
    }
    Ok(())
}

/// Prepare a fresh store, upgrade in place, or copy a user-selected older store.
pub fn prepare_setup_database(path: &Path, legacy_source: Option<&Path>) -> Result<(), String> {
    prepare(path, legacy_source)
        .map_err(|e| format!("Could not prepare usage database {}: {e}", path.display()))
}
