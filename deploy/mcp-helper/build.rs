// A sandboxed command-line tool that is not started by its own app (here: by an MCP client) must carry its own Info.plist,
// embedded in the __TEXT,__info_plist section: without a CFBundleIdentifier there, macOS refuses to set up its sandbox and
// stops it at launch. packaging/macos/build-mas.sh writes that plist (mas_bundle.py helper-plist) and names it here; any other
// build (tests, development) embeds nothing and is not sandboxed.
fn main() {
    println!("cargo:rerun-if-env-changed=RAILS_MCP_INFO_PLIST");
    if let Ok(path) = std::env::var("RAILS_MCP_INFO_PLIST") {
        if !path.is_empty() {
            assert!(!path.contains(','), "RAILS_MCP_INFO_PLIST must not contain a comma (it is passed to the linker in -Wl,...)");
            println!("cargo:rerun-if-changed={path}");
            println!("cargo:rustc-link-arg-bins=-Wl,-sectcreate,__TEXT,__info_plist,{path}");
        }
    }
}
