# One storytold app at one pinned version, built from its upstream source.
#
# Every one of these workspaces vendors storytold forks (egui/winit,
# craft-libs, media crates, ...) via [patch.crates-io]:
#   - cargoLock.outputHashes pins each git checkout (passed from flake.nix)
#   - Cargo.toml keeps patch lines the lock marks [[patch.unused]] (the full
#     egui family); cargo still validates those patch locations during
#     --offline builds, but fetchcargo cannot vendor crates outside
#     [[package]] — so postPatch strips the dead lines.
#   - craft-libs workspace manifests need cargo >= 1.96; the flake pins the
#     official rust 1.100.0 toolchain (dotfiles' nixpkgs-26.05 cargo is 1.95).
#
# Runtime: the binaries link only glibc/libgcc/alsa (dlopen everything else),
# so the platform stack goes on RUNPATH via runtimeDependencies (artcraft
# pattern). NOTE libdbus lives in dbus.lib, NOT dbus.out — dlopen()ing it
# needs the lib output on the RUNPATH (rfd's xdg-desktop-portal backend).
# The GUIs preflight with `ldconfig -p` (cannot see the RUNPATH) and look
# for a <BIN>_SKIP_LIB_CHECK env var, set via wrapProgram when present.
{
  lib,
  stdenv,
  rustPlatform,
  makeRustPlatform,
  rust-bin,
  pkg-config,
  autoPatchelfHook,
  makeWrapper,
  cmake,
  perl,
  libx11,
  libxcb,
  libxcursor,
  libxi,
  libxrandr,
  libxrender,
  libxext,
  alsa-lib,
  dbus,
  libGL,
  vulkan-loader,
  wayland,
  libxkbcommon,
  # app identity + per-app release data (from flake.nix)
  name,
  version,
  src,
  rev,
  date,
  outputHashes ? { },
  unusedPatches ? { },
  # Some workspaces lock two different git revs of the same name-version
  # (pdfcraft 0.23.2: craft-print -> winprint@8ae097ef, pdfcraft-print ->
  # winprint@5f80b9ba). importCargoLock keys outputHashes by name-version, so
  # only one of them can be pinned; let the unpinned rev fall back to
  # builtins.fetchGit instead of throwing at eval time.
  allowBuiltinFetchGit ? false,
  # Extra shell to run in postPatch, for per-app source fixups that cannot be
  # expressed through the data above (e.g. pdfcraft's duplicate winprint rev).
  postPatchExtra ? "",
  # Optional replacement Cargo.lock contents. importCargoLock reads the lock at
  # EVAL time, so a postPatch fixup is too late for it; pass the fixed-up lock
  # here when the lock has duplicate name-version git deps that cannot be
  # vendored.
  lockFileContents ? null,
  # Cargo workspace crate name, when it differs from the flake attr name
  # (craft-launcher 0.21.2 renamed its app crate to artcraft-launcher).
  crateName ? name,
  # Desktop-entry / icon basename, when it differs from `name`
  # (ai.storyteller.artcraft-launcher.*).
  assetName ? name,
  # Upstream owner/repo and homepage when not storytold/<name>
  # (mailcraft: UCSLabs/mailcraft, notecraft: AlienTechSoftware/notecraft).
  owner ? "storytold",
  repo ? name,
  homepage ? "https://github.com/${owner}/${repo}",
  # Desktop-entry id / icon basename when it differs from ai.storyteller.<name>
  # (mailcraft: io.github.billsecond.mailcraft, notecraft: com.alientechsoftware.notecraft).
  desktopId ? "ai.storyteller.${assetName}",
  # Icon source layout: "app-icon" (assets/app-icon/hicolor) or "brand"
  # (notecraft: assets/brand/notecraft-<size>.png).
  iconLayout ? "app-icon",
  # Extra workspace crates to build and install beside the app + `<name>-cli`
  # (boxcraft also ships boxcraft-server).
  extraCrates ? [ ],
  # Extra files to install under $out/share/<name>/ (e.g. boxcraft's osinfo-db
  # snapshot the app looks for next to its executable).
  installExtras ? "",
  description ? null,
  # Some apps ship only the GUI crate (fontcraft, craft-launcher); the rest
  # build the app plus its `<name>-cli` companion.
  cli ? true,
  # Optional: the harfbuzz repo checkout (storytold/harfbuzz) for apps that
  # depend on harfbuzz-subset-sys as a git dependency (wordcraft, fontcraft).
  harfbuzzSrc ? null,
}:

let
  # cargo >= 1.96 for the craft-* crates; vectorcraft 0.26+ wants 1.100.
  craftRustPlatform = makeRustPlatform {
    cargo = rust-bin.stable."1.100.0".minimal;
    rustc = rust-bin.stable."1.100.0".minimal;
  };
  allCrates = [ crateName ] ++ lib.optionals cli [ "${crateName}-cli" ] ++ extraCrates;

in
craftRustPlatform.buildRustPackage {
  pname = name;
  inherit version src;

  cargoLock =
    (
      if lockFileContents != null
      then { inherit lockFileContents; }
      else { lockFile = "${src}/Cargo.lock"; }
    )
    // {
      inherit outputHashes allowBuiltinFetchGit;
    };

  cargoBuildFlags = lib.concatMap (c: [ "-p" c ]) allCrates;
  cargoInstallFlags = lib.concatMap (c: [ "-p" c ]) allCrates;
  doCheck = false; # `cargo xtask ci` is upstream's gate (wasm target + GPU)

  # Flake-specific build cap: cargoBuildHook passes `-j $NIX_BUILD_CORES`
  # (which overrides CARGO_BUILD_JOBS), and the derivation env wins over the
  # host's `cores` setting. Without this, an uncapped host (max-jobs=auto)
  # starts N workspaces × N rustc at once (267 rustc seen on a 20-core box)
  # and OOMs. 2 jobs per app keeps that bounded; solidcraft has its own cap
  # (see solidcraft.nix) because its engine rustc alone peaks at ~12 GB.
  env = {
    NIX_BUILD_CORES = "2";
    "${lib.toUpper (builtins.replaceStrings [ "-" ] [ "_" ] name)}_BUILD_SHA" = rev;
    "${lib.toUpper (builtins.replaceStrings [ "-" ] [ "_" ] name)}_BUILD_DATE" = date;
  };

  # Strip [[patch.unused]] [patch.crates-io] lines (see header).
  postPatch =
    lib.optionalString (unusedPatches != { }) (
      lib.concatStrings (
        lib.mapAttrsToList (_v: crate: ''
          sed -i '/^${crate} = { git = "https:\/\/github.com\/storytold\//d' Cargo.toml
        '') unusedPatches
      )
    )
    + postPatchExtra;

  # nixpkgs' cargo-setup-hook (2026-11) force-exports AWS_LC_SYS_USE_SYSTEM=1,
  # OPENSSL_NO_VENDOR=1, ZSTD_SYS_USE_PKG_CONFIG=1, ... pushing every -sys
  # crate onto system libs. Our pinned-source builds vendor them all — unset
  # the forced vars so the vendored builds run (preBuild runs after the
  # hook's preConfigure exports).
  preBuild = ''
    unset AWS_LC_SYS_USE_SYSTEM OPENSSL_NO_VENDOR ZSTD_SYS_USE_PKG_CONFIG \
      LIBZ_SYS_STATIC LIBSQLITE3_SYS_USE_PKG_CONFIG LIBGIT2_NO_VENDOR \
      SODIUM_USE_PKG_CONFIG RUSTONIG_SYSTEM_LIBONIG LIBSSH2_SYS_USE_PKG_CONFIG

    # harfbuzz-subset-sys compiles ../../src/harfbuzz-subset.cc relative to its
    # crate directory, but importCargoLock vendors only the crate dir (not the
    # repo's src/). Put the harfbuzz sources where that relative path lands.
    ${lib.optionalString (harfbuzzSrc != null) ''
      vdir="$(dirname "$PWD")/cargo-vendor-dir"
      if ls "$vdir"/harfbuzz-subset-sys-* >/dev/null 2>&1; then
        hbdir="$(dirname "$vdir")/src"
        mkdir -p "$hbdir"
        cp -r ${harfbuzzSrc}/src/. "$hbdir/"
      fi
    ''}
  '';

  nativeBuildInputs = [
    pkg-config
    autoPatchelfHook
    makeWrapper
    cmake # aws-lc-sys source build (vendored)
    perl # aws-lc assembly generation
  ];
  buildInputs = [
    alsa-lib
    dbus # libdbus-sys pkg-config (stencilcraft/craft-machine)
    stdenv.cc.cc.lib
  ];
  runtimeDependencies = [
    dbus.lib
    libGL
    vulkan-loader
    wayland
    libxkbcommon
    libx11
    libxcb
    libxcursor
    libxi
    libxrandr
    libxrender
    libxext
  ];

  # Desktop entry, mime XML, and the pre-rendered hicolor icons all ship in
  # the source tree (packaging/linux + assets/app-icon) — install them so the
  # GUI shows up in app launchers instead of CLI-only installs.
  postInstall = ''
    if [ -d $src/packaging/linux ]; then
      install -Dm644 $src/packaging/linux/${desktopId}.desktop \
        $out/share/applications/${desktopId}.desktop
      if [ -f $src/packaging/linux/${desktopId}.mime.xml ]; then
        install -Dm644 $src/packaging/linux/${desktopId}.mime.xml \
          $out/share/mime/packages/${desktopId}.xml
      fi
      if [ "${iconLayout}" = "brand" ]; then
        for size in 32 64 128 256 512; do
          icon=$src/assets/brand/${assetName}-''${size}.png
          if [ -f "$icon" ]; then
            install -Dm644 "$icon" $out/share/icons/hicolor/''${size}x''${size}/apps/${desktopId}.png
          fi
        done
      else
        for icon in $src/assets/app-icon/hicolor/*/apps/${desktopId}.png; do
          [ -e "$icon" ] || continue
          size=$(basename $(dirname $(dirname $icon)))
          iconDir=$out/share/icons/hicolor/$size/apps
          mkdir -p "$iconDir"
          install -m644 "$icon" "$iconDir/"
        done
      fi
    fi
    ${installExtras}
  '';

  postFixup = ''
    for bin in $out/bin/*; do
      var="$(basename "$bin" | tr 'a-z-' 'A-Z_')_SKIP_LIB_CHECK"
      if grep -qa "$var" "$bin"; then
        wrapProgram "$bin" --set-default "$var" 1
      fi
    done
  '';

  meta = {
    description = if description == null then "storytold ${name}, built from source" else description;
    homepage = homepage;
    license = with lib.licenses; [
      mit
      asl20
    ];
    mainProgram = crateName;
    platforms = lib.platforms.linux;
  };
}
