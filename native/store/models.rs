//! The cached pricing feed is applied to models the user has actually seen,
//! even if their last session is older than the requested dashboard window.
use super::{Catalog, TOOLS, model_provider, provider};
use crate::cache::{FileStamp, stamp};
use rusqlite::{Connection, Result};
use std::{
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
};

#[derive(PartialEq, Eq)]
pub(super) struct Revision {
    path: PathBuf,
    db: FileStamp,
    wal: Option<FileStamp>,
}
impl Revision {
    pub(super) fn current(path: &Path) -> Option<Self> {
        let path = path.canonicalize().ok()?;
        let mut wal = path.as_os_str().to_owned();
        wal.push("-wal");
        Some(Self {
            db: stamp(&path)?,
            wal: stamp(Path::new(&wal)),
            path,
        })
    }
}

type Models = Vec<(&'static str, String)>;
static LAST: Mutex<Option<(Revision, Arc<Models>)>> = Mutex::new(None);

pub(super) fn prime(
    db: &Connection,
    catalog: &Catalog,
    revision: Revision,
    tool: &str,
) -> Result<()> {
    let cached = LAST
        .lock()
        .unwrap()
        .as_ref()
        .filter(|(key, _)| key == &revision)
        .map(|(_, models)| Arc::clone(models));
    let models = if let Some(hit) = cached {
        hit
    } else {
        let mut names = Vec::new();
        let mut size = 0;
        let mut stmt = db.prepare(
            "SELECT model FROM sessions WHERE provider=?1
            UNION SELECT model FROM token_events WHERE provider=?1 AND session_id IN
            (SELECT session_id FROM sessions WHERE provider=?1)",
        )?;
        for source in TOOLS {
            let mut rows = stmt.query([source])?;
            while let Some(row) = rows.next()? {
                let Ok(raw) = row.get_ref(0)?.as_str() else {
                    continue;
                };
                let name = raw.trim();
                if !name.is_empty() {
                    size += name.len();
                    names.push((source, name.to_owned()));
                }
            }
        }
        let models = Arc::new(names);
        // Never cache an old read transaction under a new file revision.
        if models.len() <= 4096
            && size <= 256 * 1024
            && Revision::current(&revision.path).as_ref() == Some(&revision)
        {
            *LAST.lock().unwrap() = Some((revision, Arc::clone(&models)));
        }
        models
    };
    for (source, name) in models.iter() {
        if tool == "all" || tool == *source {
            catalog.observe(model_provider(name, provider(source)), name);
        }
    }
    Ok(())
}
