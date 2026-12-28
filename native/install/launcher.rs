//! Codex trusts a command including its exact path. Keep PR #34's filename,
//! but publish the native executable itself there. A verified copy avoids a
//! mutable symlink, an interpreter and a second process on every capture.
use super::*;

pub(super) const NAME: &str = "launch.py";
// The exact launcher shipped by PR #34. Never replace an unrelated script.
pub(super) const LEGACY: &str = "5d6e135be4aa5ae4c418fa7219926e913cac7a59702ea23060d9d2fbe62a7921";

pub(super) fn installed(publisher: &Path) -> Result<Option<String>, String> {
    let launcher = publisher.join(NAME);
    match fs::symlink_metadata(&launcher) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("Cannot inspect {}: {e}", launcher.display())),
        Ok(m) if !m.file_type().is_file() => {
            return Err(format!(
                "Refusing non-regular launcher: {}",
                launcher.display()
            ));
        }
        _ => {}
    }
    let hash = digest(&launcher)?;
    if hash != LEGACY {
        let dir = publisher.join("releases").join(&hash);
        checked_directory(&dir)?;
        let frozen = dir.join("ai-usage-dashboard");
        if !fs::symlink_metadata(&frozen).is_ok_and(|m| m.file_type().is_file())
            || digest(&frozen)? != hash
        {
            return Err(format!(
                "Refusing unknown launcher or corrupt release: {}",
                launcher.display()
            ));
        }
    }
    Ok(Some(hash))
}

pub(super) fn activate<T>(
    publisher: &Path,
    release: &Path,
    hash: &str,
    publish_settings: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    // Only installers take this lock. A running hook keeps its original inode.
    #[cfg(unix)]
    let _lock = {
        let dir = File::open(publisher).map_err(|e| e.to_string())?;
        dir.lock()
            .map_err(|e| format!("Cannot lock publisher: {e}"))?;
        dir
    };
    let launcher = publisher.join(NAME);
    let previous = installed(publisher)?;
    if previous.as_deref() == Some(hash) {
        return publish_settings();
    }
    let legacy = previous.as_deref() == Some(LEGACY);
    let backup = previous.as_ref().map(|_| {
        if legacy {
            publisher.join(format!(
                "launch.py.{}.bak",
                Utc::now().format("%Y%m%dT%H%M%S%.6fZ")
            ))
        } else {
            temp_name(publisher, "previous-launcher")
        }
    });
    let staged = temp_name(publisher, "codex-launcher");
    copy_verified(release, &staged, hash)?;
    let stage = (|| {
        if let Some(path) = &backup {
            fs::hard_link(&launcher, path)
                .map_err(|e| format!("Cannot back up Codex launcher: {e}"))?;
        }
        if let Err(e) = fs::rename(&staged, &launcher) {
            if let Some(path) = &backup {
                let _ = fs::remove_file(path);
            }
            return Err(format!("Cannot activate Codex launcher: {e}"));
        }
        Ok(())
    })();
    if let Err(e) = stage {
        let _ = fs::remove_file(&staged);
        return Err(e);
    }
    match publish_settings() {
        Err(error) => {
            let restored = match backup {
                Some(path) => fs::rename(path, &launcher),
                None => fs::remove_file(&launcher),
            };
            restored
                .map_err(|e| format!("{error}. Could not restore {}: {e}", launcher.display()))?;
            Err(error)
        }
        Ok(value) => {
            if let Some(path) = backup {
                if legacy {
                    println!("Previous Python launcher backed up to {}", path.display());
                } else if let Err(e) = fs::remove_file(&path) {
                    eprintln!("Could not remove {}: {e}", path.display());
                }
            }
            println!("Activated Codex release {hash} at {}", launcher.display());
            Ok(value)
        }
    }
}
