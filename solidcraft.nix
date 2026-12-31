# SolidCraft (tangency-labs) — parametric 3D CAD in pure Rust, pinned to
# v0.78.0. Separate from the storytold suite. Mirrors upstream's own
# flake.nix package: the app dlopens the Wayland/EGL/dbus stack at runtime,
# so the libs go on LD_LIBRARY_PATH via wrapProgram (not just RUNPATH), and
# Mesa drivers come from /run/opengl-driver.
{
  lib,
  makeRustPlatform,
  rust-bin,
  makeWrapper,
  pkg-config,
  zenity,
  libx11,
  libxcb,
  libxcursor,
  libxi,
  libxrandr,
  libxrender,
  libxext,
  alsa-lib,
  dbus,
  libglvnd,
  vulkan-loader,
  wayland,
  libxkbcommon,
  zstd,
}:

let
  craftRustPlatform = makeRustPlatform {
    cargo = rust-bin.stable."1.100.0".minimal;
    rustc = rust-bin.stable."1.100.0".minimal;
  };

  runtimeLibs = [
    wayland
    libxkbcommon
    libglvnd
    vulkan-loader
    dbus
    libx11
    libxcb
    libxcursor
    libxi
    libxrandr
    libxrender
    libxext
  ];

  libraryPath = "${lib.makeLibraryPath runtimeLibs}:/run/opengl-driver/lib";
in
craftRustPlatform.buildRustPackage rec {
  pname = "solidcraft";
  version = "0.78.0";

  # builtins.fetchTree (not fetchFromGitHub): importCargoLock reads
  # Cargo.lock at eval time; a derivation src turns that into an IFD build.
  src = builtins.fetchTree {
    type = "github";
    owner = "tangency-labs";
    repo = "solidcraft";
    rev = "318a4414547e57c9b0b740f4b11eef6e08ffc9c9"; # v0.78.0 (2026-12-30)
    narHash = "sha256-sa1klNqsKnoubzkwLKqonJMJVkR5DTNmWjT0j4Dz2nk=";
  };

  cargoLock = {
    lockFile = "${src}/Cargo.lock";
    # Covers the temporary wgpu/naga backport in Cargo.toml.
    outputHashes."wgpu-30.0.2" = "sha256-6C19DOejqQvIhuKFehblBBVo+02JQX7d9ZpmhaSP0AM=";
  };

  cargoBuildFlags = [
    "-p"
    "solidcraft"
    "-p"
    "solidcraft-cli"
  ];
  cargoInstallFlags = [
    "-p"
    "solidcraft"
    "-p"
    "solidcraft-cli"
  ];
  doCheck = false;

  # Flake-specific build cap (see package.nix): solidcraft-engine's rustc peaked
  # at ~12 GB (measured at -j 1 on a 120 GB box). The 16 GB GH runner OOMs at
  # -j 2 (two concurrent rustc/codegen threads; cargo-auditable reports
  # "rustc was terminated by a deadly signal"). Keep the derivation default at
  # 1 so an uncapped/small host is safe, then size up in preBuild from the
  # memory the sandbox actually sees: 16 GB per job, capped at 4. cargoBuildHook
  # runs after preBuild, so the exported value wins over the derivation env.
  env.NIX_BUILD_CORES = "1";

  preBuild = ''
    if [ -r /proc/meminfo ]; then
      mem_gb=$(( $(awk '/^MemTotal:/ {print $2}' /proc/meminfo) / 1048576 ))
      jobs=$(( mem_gb / 16 ))
      if [ "$jobs" -lt 1 ]; then jobs=1; fi
      if [ "$jobs" -gt 4 ]; then jobs=4; fi
      export NIX_BUILD_CORES="$jobs"
    fi
  '';

  nativeBuildInputs = [
    makeWrapper
    pkg-config
  ];
  buildInputs = runtimeLibs ++ [
    alsa-lib
    zstd
  ];

  postInstall = ''
    install -Dm644 assets/platforms/linux/io.tangencylabs.solidcraft.desktop \
      $out/share/applications/io.tangencylabs.solidcraft.desktop
    install -Dm644 assets/platforms/linux/io.tangencylabs.solidcraft.workshop-links.desktop \
      $out/share/applications/io.tangencylabs.solidcraft.workshop-links.desktop
    install -Dm644 assets/platforms/linux/io.tangencylabs.solidcraft.mime.xml \
      $out/share/mime/packages/io.tangencylabs.solidcraft.xml
    for size in 16 24 32 48 64 128 256 512; do
      icon=$out/share/icons/hicolor/''${size}x''${size}/apps/io.tangencylabs.solidcraft.png
      mkdir -p "$(dirname "$icon")"
      install -m644 assets/icons/app/linux/exports/hicolor/''${size}x''${size}/apps/io.tangencylabs.solidcraft.png "$icon"
      mkdir -p $out/share/icons/hicolor/''${size}x''${size}/mimetypes
      install -m644 assets/icons/documents/linux/exports/hicolor/''${size}x''${size}/mimetypes/*.png \
        $out/share/icons/hicolor/''${size}x''${size}/mimetypes/
    done
  '';

  postFixup = ''
    wrapProgram $out/bin/solidcraft \
      --prefix LD_LIBRARY_PATH : "${libraryPath}" \
      --suffix PATH : "${lib.makeBinPath [ zenity ]}" \
      --set-default XDG_DATA_DIRS /usr/local/share:/usr/share \
      --prefix XDG_DATA_DIRS : "$out/share:/run/opengl-driver/share"
  '';

  meta = {
    description = "SolidCraft: open-source parametric 3D CAD app, built from source";
    homepage = "https://github.com/tangency-labs/solidcraft";
    license = with lib.licenses; [
      mit
      asl20
    ];
    mainProgram = "solidcraft";
    platforms = lib.platforms.linux;
  };
}
