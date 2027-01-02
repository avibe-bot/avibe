//! Test-only sender for avault's offline Go peer, built in a disposable avault
//! checkout with that revision's own blind-box implementation. No file input.
use avault_core::{seal_blind_box, BlindBoxContext};
use base64::{engine::general_purpose::STANDARD as B64, Engine};
use serde_json::Value;
use std::io;

fn main() {
    let challenge: Value = serde_json::from_reader(io::stdin().lock()).unwrap();
    let context = BlindBoxContext::external_source_connect(
        challenge["source_id"].as_str().unwrap(),
        &B64.decode(challenge["nonce"].as_str().unwrap()).unwrap(),
        challenge["expires_at_unix"].as_u64().unwrap(),
    )
    .unwrap();
    let blind = seal_blind_box(
        challenge["public_key"].as_str().unwrap(),
        format!("ops_{}", "a".repeat(200)).as_bytes(),
        &context,
    )
    .unwrap();
    serde_json::to_writer(io::stdout().lock(), &blind).unwrap();
}
