//! Use exactly the same files as the Python server, including lazy-loaded scripts.
use std::{
    env, fs,
    hash::{DefaultHasher, Hash, Hasher},
    path::PathBuf,
};

fn main() {
    // The staged background executable can move on every launch. Tie its
    // disposable bill cache to the code and rates that produced the result.
    let mut bill = DefaultHasher::new();
    for path in [
        "Cargo.lock",
        "native/aggregate.rs",
        "native/cache/month.rs",
        "native/period.rs",
        "native/pricing.rs",
        "native/pricing/bundled.json",
        "native/pricing/feed.rs",
        "native/store.rs",
        "native/store/models.rs",
        "native/store/paired.rs",
        "native/types.rs",
        "native/views.rs",
    ] {
        println!("cargo:rerun-if-changed={path}");
        fs::read(path).unwrap().hash(&mut bill);
    }
    println!("cargo:rustc-env=BILL_REVISION={:016x}", bill.finish());

    let root = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap()).join("src");
    println!("cargo:rerun-if-changed=src/static");
    println!("cargo:rerun-if-changed=src/templates/index.html");
    let mut html = fs::read_to_string(root.join("templates/index.html")).unwrap();
    let mut assets = String::from("&[\n");
    for kind in ["css", "js"] {
        let dir = root.join("static").join(kind);
        let mut files: Vec<_> = fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .collect();
        files.sort();
        for path in files {
            if path.extension().and_then(|s| s.to_str()) != Some(kind) {
                continue;
            }
            let url = format!(
                "/static/{kind}/{}",
                path.file_name().unwrap().to_str().unwrap()
            );
            let mut hash = DefaultHasher::new();
            fs::read(&path).unwrap().hash(&mut hash);
            html = html.replace(
                &format!("\"{url}\""),
                &format!("\"{url}?v={:x}\"", hash.finish()),
            );
            assets.push_str(&format!("({url:?}, include_bytes!({path:?})),\n"));
        }
    }
    assets.push(']');
    let dest = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    fs::write(dest.join("assets.rs"), assets).unwrap();
    fs::write(dest.join("index.html"), html).unwrap();
}
