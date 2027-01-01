// Run as a temporary example in the pinned upstream checkout.
#[allow(dead_code)]
#[path = "../tests/central_files/mod.rs"]
mod central_files;

use ed25519_dalek::SigningKey;
use serde_json::json;
use std::{fs, path::Path};

fn main() {
    let dir = Path::new("fixture").canonicalize().unwrap();
    let toolchain = "leanprover/lean4:v4.36.0";
    let key = SigningKey::from_bytes(&[1; 32]);
    let extension = SigningKey::from_bytes(&[2; 32]);
    let module = fs::read("Tiny.olean").unwrap();
    central_files::install_official_only(&dir, "env-v1", toolchain, &[("Tiny", &module)], &key);
    let trust = json!({
        "version": 1, "base_threshold": 1, "extension_threshold": 1,
        "base_keys": [hex::encode(key.verifying_key().to_bytes())],
        "extension_keys": [hex::encode(extension.verifying_key().to_bytes())],
    });
    fs::write(dir.join("pack-trust.json"), trust.to_string()).unwrap();
    // No worker claims jobs in this test. External pack downloads are unreachable.
    let env = json!({"env-v1": {"toolchain": toolchain, "base_packs": [{
        "pack_id": "unused", "bao_root": "ab".repeat(32), "size": 1048576,
        "r2_url": "https://packs.invalid/base.pack", "manifest_size": 4096,
        "manifest_url": "https://packs.invalid/base.json",
        "outboard_url": "https://packs.invalid/base.obao", "p2p_peers": []
    }]}});
    fs::write(dir.join("environments.json"), env.to_string()).unwrap();
}
