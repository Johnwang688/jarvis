# rust-anim

This is the built WebGL2 orb from the owner's rust-anim crate, licensed under
MIT as declared in its `Cargo.toml`.

Build it with wasm-pack (`npm run build` in the crate) and **remap local
paths out of the binary**: this repository is public, and Rust embeds source
paths (including the cargo registry under the user's home folder) in the wasm.
Set `RUSTFLAGS` to `--remap-path-prefix=<cargo home>=/cargo
--remap-path-prefix=<crate folder>=/rust-anim` for the build, then check that
`strings -n 6 pkg/rust_anim_bg.wasm` shows no home-folder path. Copy the six
files below from the build into the corresponding `pkg/` and `js/` folders
here. The SHA-256 digests identify the vendored build.

```text
1325245916010c2df64a8ad6db69d6ac4209e9799bda3acf1e6e70b9f4f358eb  pkg/rust_anim.d.ts
a102183daee017816dab3e16aef583cf99fbe661eed38ed5c3958ac078466f52  pkg/rust_anim.js
e5d954d87412e786d10dfd41fcc07193e273b02ba4f0624016d33fd1e590d21d  pkg/rust_anim_bg.wasm
21dd0f66cb647188955ad087a63840068ff8fac68c0ffe676bf2a01a8a3db83b  js/presets.js
ecc491de06b4d799b5b99d0786802e4fe5d21cae66e74e2acd7c018b30f8b2bd  js/rust-anim.d.ts
7aed2d47a8612476171349a0f2f1a70f4dd16e32e755ed08601b903f9e7d973c  js/rust-anim.js
```
