use std::{
    ffi::CString,
    fs::{self, File, OpenOptions},
    io::{self, Write},
    os::{
        fd::{AsRawFd, FromRawFd},
        raw::{c_char, c_int},
        unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt},
    },
    path::Path,
    process::{Command, Stdio},
    sync::atomic::{AtomicU64, Ordering},
};

#[cfg(test)]
#[path = "configure/tests.rs"]
mod tests;

#[cfg(target_os = "macos")]
const O_NOFOLLOW: c_int = 0x100;
#[cfg(target_os = "macos")]
const O_DIRECTORY: c_int = 0x100000;
#[cfg(target_os = "macos")]
const O_CREAT: c_int = 0x200;
#[cfg(target_os = "macos")]
const O_EXCL: c_int = 0x800;
#[cfg(not(target_os = "macos"))]
const O_NOFOLLOW: c_int = 0x20000;
#[cfg(not(target_os = "macos"))]
const O_DIRECTORY: c_int = 0x10000;
#[cfg(not(target_os = "macos"))]
const O_CREAT: c_int = 0x40;
#[cfg(not(target_os = "macos"))]
const O_EXCL: c_int = 0x80;
const O_WRONLY: c_int = 1;
static COUNTER: AtomicU64 = AtomicU64::new(0);

unsafe extern "C" {
    fn openat(fd: c_int, path: *const c_char, flags: c_int, ...) -> c_int;
    fn mkdirat(fd: c_int, path: *const c_char, mode: c_int) -> c_int;
    fn renameat(oldfd: c_int, old: *const c_char, newfd: c_int, new: *const c_char) -> c_int;
    fn unlinkat(fd: c_int, path: *const c_char, flags: c_int) -> c_int;
}
fn name(value: &str) -> CString {
    CString::new(value).expect("fixed filename")
}
fn child(dir: &File, path: &CString, flags: c_int, mode: c_int) -> io::Result<File> {
    // SAFETY: the directory descriptor and C string stay valid for the call.
    let raw = unsafe { openat(dir.as_raw_fd(), path.as_ptr(), flags, mode) };
    if raw < 0 {
        Err(io::Error::last_os_error())
    } else {
        // SAFETY: openat returns a newly owned descriptor on success.
        Ok(unsafe { File::from_raw_fd(raw) })
    }
}
fn save(home: &Path, input: &str) -> io::Result<()> {
    let key = input.trim();
    if key.is_empty()
        || !input.is_ascii()
        || input.bytes().any(|c| c < 32 || c == 127)
        || key.bytes().any(|c| c.is_ascii_whitespace())
    {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid key"));
    }
    let config = home.join(".config");
    match fs::DirBuilder::new().mode(0o700).create(&config) {
        Ok(()) => {}
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
        Err(e) => return Err(e),
    }
    let base = OpenOptions::new()
        .read(true)
        .custom_flags(O_DIRECTORY | O_NOFOLLOW)
        .open(config)?;
    let appname = name("ai-usage-dashboard");
    // SAFETY: parent handle is open and appname contains no NUL.
    if unsafe { mkdirat(base.as_raw_fd(), appname.as_ptr(), 0o700) } != 0 {
        let e = io::Error::last_os_error();
        if e.kind() != io::ErrorKind::AlreadyExists {
            return Err(e);
        }
    }
    let dir = child(&base, &appname, O_DIRECTORY | O_NOFOLLOW, 0)?;
    dir.set_permissions(fs::Permissions::from_mode(0o700))?;
    let target = name("artificial-analysis.key");
    for _ in 0..20 {
        let temporary = name(&format!(
            ".key-{}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        let mut file = match child(
            &dir,
            &temporary,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
            0o600,
        ) {
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            result => result?,
        };
        let result = (|| {
            file.set_permissions(fs::Permissions::from_mode(0o600))?;
            file.write_all(key.as_bytes())?;
            file.sync_all()?;
            // SAFETY: both names are relative to the same held directory descriptor.
            if unsafe {
                renameat(
                    dir.as_raw_fd(),
                    temporary.as_ptr(),
                    dir.as_raw_fd(),
                    target.as_ptr(),
                )
            } != 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        })();
        if result.is_err() {
            // SAFETY: removes only our temporary file from the held directory.
            unsafe {
                unlinkat(dir.as_raw_fd(), temporary.as_ptr(), 0);
            }
        }
        return result;
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "temporary file collision",
    ))
}

pub fn run(args: &[String]) -> Result<(), String> {
    if !args.is_empty() {
        return Err("configure-aa takes no options".into());
    }
    println!("An optional free Artificial Analysis key enables task-based model estimates.");
    println!("Get a key at https://artificialanalysis.ai/api-key-management-redirect");
    // A controlling terminal is required. The shell restores the original terminal
    // state even on interruption; the secret is passed back through a private pipe.
    let script = r#"exec </dev/tty || exit 1
old=$(stty -g) || exit 1
trap 'stty "$old" </dev/tty; printf "\\n" >/dev/tty' EXIT
trap 'exit 1' HUP INT TERM
stty -echo || exit 1
printf 'Artificial Analysis API key: ' >/dev/tty
IFS= read -r key || exit 1
printf '%s' "$key""#;
    let output = Command::new("/bin/sh")
        .args(["-c", script])
        .stdin(Stdio::null())
        .output()
        .map_err(|_| "Could not read the key from a terminal.")?;
    if !output.status.success() {
        return Err("Could not read the key from a terminal.".into());
    }
    let key = std::str::from_utf8(&output.stdout).map_err(|_| "Invalid key.")?;
    let home = std::env::var_os("HOME").ok_or("HOME is not set.")?;
    save(Path::new(&home), key).map_err(|_| "Could not save the key.")?;
    println!("Key saved. Close and reopen the model simulator to use it.");
    Ok(())
}
