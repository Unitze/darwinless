{
  description = "Linux build environment for Darwinless";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs = { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      launch = pkgs.writeShellScript "darwinless-command" ''
        if [ "$#" -eq 0 ]; then
          exec bash
        fi
        exec "$@"
      '';
      fhs = pkgs.buildFHSEnv {
        name = "darwinless-fhs";
        targetPkgs = p: with p; [
          bashInteractive coreutils findutils gnugrep gnused gawk git curl cacert
          python312 ruby ccache pkg-config gnumake stdenv.cc stdenv.cc.cc glibc.dev linuxHeaders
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
