{
  description = "Linux build environment for Darwinless";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs = { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      swiftVersion = "6.4.3";
      swiftRelease = "swift-${swiftVersion}-RELEASE";
      swiftToolchain = pkgs.runCommand "swift-toolchain-${swiftVersion}" {
        src = pkgs.fetchurl {
          url = "https://download.swift.org/swift-${swiftVersion}-release/ubuntu2404/${swiftRelease}/${swiftRelease}-ubuntu24.04.tar.gz";
          hash = "sha256-lFbpW8v3OEnd5EyQ6UxuT3R/crNfcIket+qFYqKuogI=";
        };
      } ''
        mkdir -p "$out"
        tar -xzf "$src" -C "$out" --strip-components=1
      '';
      xtoolVersion = "2.0.0-beta.2";
      xtoolImage = pkgs.appimageTools.extract {
        pname = "xtool";
        version = xtoolVersion;
        src = pkgs.fetchurl {
          url = "https://github.com/xtool-org/xtool/releases/download/${xtoolVersion}/xtool-x86_64.AppImage";
          hash = "sha256-US/OKZ1IsMWee9Mnh6B+zQGNYaUp7Rd1e5AZ1wmmZ/0=";
        };
      };
      # Run the extracted AppImage in the existing FHS environment.
      xtool = pkgs.writeShellScriptBin "xtool" ''
        exec ${xtoolImage}/usr/bin/xtool "$@"
      '';
      # CocoaPods can resolve and integrate pods on Linux without Xcode.
      cocoapods = pkgs.cocoapods.override {
        bundlerApp = args: pkgs.bundlerApp (args // {
          meta = args.meta // {
            platforms = args.meta.platforms ++ pkgs.lib.platforms.linux;
          };
        });
      };
      launch = pkgs.writeShellScript "darwinless-command" ''
        export PATH="${swiftToolchain}/usr/bin:$PATH"
        if [ "$#" -eq 0 ]; then
          exec bash
        fi
        exec "$@"
      '';
      fhs = pkgs.buildFHSEnv {
        name = "darwinless-fhs";
        targetPkgs = p: with p; [
          bashInteractive coreutils findutils gnugrep gnused gawk git curl cacert
          python312 ruby cocoapods xtool ccache pkg-config gnumake stdenv.cc stdenv.cc.cc glibc.dev linuxHeaders
          unzip zip xz zstd file rsync which
          alsa-lib libpulseaudio dbus expat fontconfig freetype gdk-pixbuf glib gtk3 icu
          libglvnd libdrm libunwind libedit libxml2 libxslt libjpeg libpng
          # Provide libncurses.so.6 and libtinfo.so.6 for the Ubuntu Swift toolchain.
          (ncurses.override { unicodeSupport = false; withTermlib = true; withCxx = false; })
          libuuid.lib libxml2_13
          nss nspr openssl sqlite zlib gmp krb5 e2fsprogs.out libusb1 libimobiledevice libplist
          libx11 libxcb libxcomposite libxcursor libxdamage libxext libxfixes
          libxi libxinerama libxrandr libxrender libxscrnsaver libxtst
        ];
        runScript = "${launch}";
      };
    in
    {
      packages.${system}.default = fhs;
      apps.${system}.default = {
        type = "app";
        program = "${fhs}/bin/darwinless-fhs";
      };
    };
}
