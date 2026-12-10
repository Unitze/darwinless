# Darwinless

**Build Unity IPAs on Linux/Windows WSL.**

Darwinless turns Unity's exported iOS Xcode project into an ARM64 IPA. It compiles IL2CPP with Clang, builds the Xcode project with xtool, and checks the packaged IPA. It uses the app name, bundle ID, version, and extensions defined by the input project.

## Highlights

- **Faster rebuilds** with incremental Unity exports and IL2CPP object caching through ccache.
- **Low-memory defaults** with separate compile and link job limits and sequential project setup.
- **Lean Xcode staging** that keeps runtime headers and skips generated IL2CPP sources in the Xcode copy.
- **CocoaPods and launch-screen support** with locked dependencies when a `Podfile.lock` is present and optional conversion of Unity's standard launch storyboards.
- **IPA validation** for ARM64 iOS binaries, Unity data, and runtime dependencies of the app and its embedded extensions.

## Usage

### Requirements

- Build from a Linux shell, including WSL on Windows. Darwinless uses Python 3.12+, xtool 2 with Xcode-project support, a registered iPhoneOS SDK, and a Linux Swift 6.4 toolchain with `clang`, `clang++`, and `llvm-ar`.
- To export from Unity, use Unity 6.3 with iOS Build Support and an active Unity license. You can export with the Windows Editor and build the exported project in WSL.
- Install CocoaPods for projects with a `Podfile`, and provide Linux-compatible `actool` or `ibtool` when your project's resources require them. If `ccache` is on `PATH`, Darwinless reuses compiled IL2CPP objects across builds.

Open your distribution below to set up the build environment and register the iPhoneOS SDK.

<details>
<summary>Ubuntu 24.04 / 26.04 and Debian 13 (including WSL)</summary>

```sh
sudo apt update
sudo apt install python3 git curl ca-certificates gnupg unzip xz-utils zstd \
  build-essential pkg-config ruby ruby-dev ccache
```

If you need Swift 6.4, install it with Swiftly. Run these commands in Bash from a temporary directory. If Swiftly is already installed, start with `swiftly install --use 6.4`.

```bash
curl -fsSLo swiftly.tar.gz "https://download.swift.org/swiftly/linux/swiftly-$(uname -m).tar.gz"
tar -xzf swiftly.tar.gz
./swiftly init --skip-install
. "${SWIFTLY_HOME_DIR:-$HOME/.local/share/swiftly}/env.sh"
swiftly install --use 6.4
```

Install any system packages Swiftly reports as missing. Use the actual toolchain binaries for the build so Darwinless picks up the matching LLVM tools. [Swift Linux installation](https://www.swift.org/install/linux/)

```sh
swift_bin="$(swiftly use --print-location)/usr/bin"
export PATH="$swift_bin:$PATH"
swift --version
clang --version
llvm-ar --version
```

</details>

<details>
<summary>Arch Linux</summary>

```sh
sudo pacman -Syu --needed python git curl ca-certificates unzip xz zstd \
  base-devel ruby ruby-stdlib ccache
```

Swift.org does not publish an Arch-specific toolchain. Use a compatible Swift 6.4 toolchain or run Darwinless in a supported Linux container. [Swift platform support](https://www.swift.org/platform-support/)

</details>

<details>
<summary>NixOS (x86-64)</summary>

With flakes enabled, run this from the Darwinless checkout. On the first run, Nix fetches Swift 6.4 with its Clang and LLVM tools, xtool 2, and CocoaPods. All are available on `PATH` inside the build environment.

```sh
nix run .
```

Register the iPhoneOS SDK once from your Xcode archive. [Apple Developer Downloads](https://developer.apple.com/download/all/?q=Xcode)

```sh
nix run . -- xtool sdk install /path/to/Xcode.xip
```

You can also run build commands directly from the checkout. Darwinless finds the bundled tools on `PATH`.

```sh
nix run . -- swift --version
nix run . -- xtool --version
nix run . -- pod --version
nix run . -- python3 darwinless.py build out/xcode out/Game.ipa --lean-xcode-copy
```

</details>

<details>
<summary>xtool 2 and iPhoneOS SDK</summary>

If your environment does not provide xtool, install its 2.0 beta AppImage for your architecture. This release supports the `.xcodeproj` and `.xcworkspace` formats exported by Unity. [xtool 2.0 beta 2 release](https://github.com/xtool-org/xtool/releases/tag/2.0.0-beta.2)

```sh
curl -fsSLo xtool.AppImage \
  "https://github.com/xtool-org/xtool/releases/download/2.0.0-beta.2/xtool-$(uname -m).AppImage"
install -Dm755 xtool.AppImage "$HOME/.local/bin/xtool"
export PATH="$HOME/.local/bin:$PATH"
xtool --help
```

If the AppImage reports a FUSE error, run `export APPIMAGE_EXTRACT_AND_RUN=1` in your build shell and try again. [AppImage FUSE troubleshooting](https://docs.appimage.org/user-guide/troubleshooting/fuse.html)

Download an Xcode `.xip` from Apple. With Swift 6.4 on `PATH`, register the iPhoneOS SDK from that archive. [Apple Developer Downloads](https://developer.apple.com/download/all/?q=Xcode)

```sh
xtool sdk install /path/to/Xcode.xip
```

</details>

<details>
<summary>CocoaPods (for projects with a Podfile)</summary>

If `pod` is already available in your build environment, skip this installation.

```sh
gem install --user-install cocoapods
export PATH="$(ruby -r rubygems -e 'puts Gem.user_dir')/bin:$PATH"
pod --version
```

Add the `export` line to your shell startup file to make `pod` available in new shells. [CocoaPods installation](https://guides.cocoapods.org/using/getting-started.html#sudo-less-installation)

</details>

### Export a Unity project

Copy `editor/DarwinlessExport.cs` to your project's `Assets/Editor/` directory, enable the scenes you want to build, and select the iOS Device SDK.

```sh
python3 darwinless.py export /path/to/unity-project out/xcode \
  --unity /path/to/Unity --append
```

For the Windows Editor, run this in PowerShell.

```powershell
python .\darwinless.py export C:\Projects\MyGame C:\Projects\MyGame\out\xcode --unity "C:\path\to\Unity.exe" --append
```

Use `/mnt/c/Projects/MyGame/out/xcode` as the input to the `build` command in WSL.

`--append` creates the output on the first run and updates it in place on later runs when Unity supports incremental export. To use your own Unity build method, supply `--execute-method Namespace.Class.Method`. The CLI passes the absolute output path in `DARWINLESS_EXPORT_PATH`.

### Build and inspect an IPA

```sh
python3 darwinless.py build out/xcode out/Game.ipa \
  --xtool /path/to/xtool --llvm-bin /path/to/swift/usr/bin \
  --lean-xcode-copy
python3 darwinless.py inspect out/Game.ipa
```

- `--lean-xcode-copy` skips generated IL2CPP inputs in the Xcode staging copy. Omit it if a custom Xcode build phase reads those inputs.
- `--unity-launch-images` converts Unity's standard launch storyboards to launch images. Custom storyboards still require a compatible `ibtool`.
- `--jobs` and `--link-jobs` set compile and Swift Build concurrency, respectively. Both default to two. `--parallel-setup` lets IL2CPP compilation overlap with project staging and CocoaPods setup.
- `--work-dir` selects the workspace for staged files and logs. Use `--cache-dir` to move the compiler cache or `--no-ccache` to disable it.

Run `python3 darwinless.py build --help` for the full option list. To package an existing Unity app, use `python3 darwinless.py pack /path/to/Game.app out/Game.ipa`. Set up distribution signing and provisioning separately for the app and any extensions.

<details>
<summary>Build a Linux-compatible actool</summary>

If your SDK setup lacks `actool`, this is the version used to test the standard Unity launch images. Install it in the SDK platform tools directory so xtool can find it.

```sh
git clone https://github.com/joshuaswarren/omarchy-apple-dev.git
git -C omarchy-apple-dev checkout --detach 02d77ef15dbad57105d96a8fa3f2f2c3db0e351d
swift build --package-path omarchy-apple-dev/tools/darwin-tools -c release --product actool
actool_bin="$(swift build --package-path omarchy-apple-dev/tools/darwin-tools -c release --show-bin-path)"
sdk_tools="${XDG_CONFIG_HOME:-$HOME/.config}/xtool/darwin.xtoolsdk/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/usr/bin"
mkdir -p "$sdk_tools"
install -m 755 "$actool_bin/actool" "$sdk_tools/actool"
```

</details>

### Tests

Run the test suite with `python3 -m unittest discover -s tests -v`.

## Credits

- Unity provides the Editor, iOS project export, and IL2CPP. [Unity iOS build documentation](https://docs.unity.com/en-us/engine/6000.3/manual/platform-specific/iphone/ios-building-and-delivering/build-process)
- xtool builds the exported Xcode project with the Swift toolchain. [xtool](https://github.com/xtool-org/xtool) · [Swift](https://swift.org/install/linux/)
- CocoaPods resolves native dependencies, and ccache caches IL2CPP compilation. [CocoaPods](https://github.com/CocoaPods/CocoaPods) · [ccache](https://ccache.dev/)
- Joshua Warren's Darwin tools provide the Linux `actool` implementation used for testing. [darwin-tools](https://github.com/joshuaswarren/omarchy-apple-dev/tree/02d77ef15dbad57105d96a8fa3f2f2c3db0e351d/tools/darwin-tools)
