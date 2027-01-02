use std::env;

fn main() {
    println!("cargo:rerun-if-env-changed=CECLI_RUNTIME_SPEC");

    let spec = env::var("CECLI_RUNTIME_SPEC").unwrap_or_else(|_| "cecli-dev".to_string());
    println!("cargo:rustc-env=CECLI_RUNTIME_SPEC={spec}");

    let manifest = tauri_build::AppManifest::new()
        .commands(&["set_overlay_mode", "start_overlay_drag"]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(manifest))
        .expect("failed to run tauri-build");
}
