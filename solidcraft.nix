# SolidCraft (tangency-labs) — parametric 3D CAD in pure Rust, pinned to
# v0.72.0. Separate from the storytold suite. Mirrors upstream's own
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
  version = "0.72.0";

  # builtins.fetchTree (not fetchFromGitHub): importCargoLock reads
  # Cargo.lock at eval time; a derivation src turns that into an IFD build.
  src = builtins.fetchTree {
    type = "github";
    owner = "tangency-labs";
    repo = "solidcraft";
    rev = "6300d9e68c0b2c1c155bb7494e0ecd9bbcc7e45b"; # v0.72.0 (2026-12-24)
    narHash = "sha256-aUmEwaie9Et6LLohPeWqMdqyrISGfjz2ym1UPVCoFT0=";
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

  # Flake-specific build cap (see package.nix): solidcraft-engine's rustc needs
  # several GiB; -j 4 on the 16GB GH runner gets it SIGKILLed (cargo-auditable:
  # "rustc was terminated by a deadly signal"). env wins over the host cores.
  env.NIX_BUILD_CORES = "2";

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
