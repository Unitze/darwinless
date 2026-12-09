from argparse import Namespace
import json
from pathlib import Path
import plistlib
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from darwinless import export, incomplete_marker, prepare_inputs, reserve_export, stage_project
from gameassembly import compile_archives
from ipa import Invalid, package
from xcode_project import prepare_project


def mach_string(command, text, prefix=()):
    string = text.encode() + b"\0"
    offset = 12 + 4 * len(prefix)
    # Pad the load command to an 8-byte boundary.
    string += b"\0" * (-(offset + len(string)) % 8)
    return struct.pack(f"<{3 + len(prefix)}I", command, offset + len(string), offset, *prefix) + string


def mach_image(kind, libraries=(), rpaths=()):
    size = 512
    commands = [
        struct.pack("<II16sQQQQiiII", 0x19, 72, b"__TEXT", 0, size, 0, size, 7, 5, 0, 0),
        struct.pack("<6I", 0x32, 24, 2, 0xF0000, 0, 0),
    ]
    if kind == 2:
        commands.append(struct.pack("<IIQQ", 0x80000028, 24, 400, 0))
    else:
        commands.append(mach_string(0xD, "@rpath/Helper.dylib", (0, 0, 0)))
    for dependency in libraries:
        commands.append(mach_string(0xC, dependency, (0, 0, 0)))
    for rpath in rpaths:
        commands.append(mach_string(0x8000001C, rpath))
    body = b"".join(commands)
    header = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, kind, len(commands), len(body), 0, 0)
    return (header + body).ljust(size, b"\0")


def put_plist(path, identifier, executable, kind, **extra):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({
        "CFBundleIdentifier": identifier, "CFBundleExecutable": executable,
        "CFBundlePackageType": kind, **extra,
    }))


class ProjectTests(unittest.TestCase):
    def test_low_memory_build_prepares_xcode_after_compiling(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            put_plist(source / "Info.plist", "net.example.game", "Game", "APPL")
            sdk = root / "sdk"
            sdk.mkdir()
            (sdk / "SDKSettings.json").write_text("{}", encoding="utf-8")
            args = Namespace(work_dir=root / "work", sdk=sdk, sdk_tools=None, llvm_bin=root,
                             xtool="xtool", no_ccache=True, cache_dir=None, deployment_target=None,
                             jobs=1, link_jobs=2, parallel_setup=False, lean_xcode_copy=True)
            order = []
            with (
                patch("darwinless.validate_export"),
                patch("darwinless.executable", side_effect=Path),
                patch("darwinless.compile_archives", side_effect=lambda *_a, **_kw: order.append("compile")) as compile,
                patch("darwinless.prepare_xcode", side_effect=lambda *_a: order.append("stage")),
            ):
                project, _, _, _, env = prepare_inputs(args, source, root / "App.ipa")
            self.assertEqual(order, ["compile", "stage"])
            self.assertEqual(compile.call_args.args[-1], 1)
            self.assertEqual(env["SchedulerLaneWidth"], "2")
            self.assertEqual(Path(env["TMPDIR"]), project.parent / "tmp")

    def test_lean_copy_preserves_runtime_headers_and_original_export(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "export"
            files = (
                "Il2CppOutputProject/Source/il2cppOutput/generated.cpp",
                "Il2CppOutputProject/Source/custom.txt",
                "Il2CppOutputProject/IL2CPP/build/tool",
                "Il2CppOutputProject/IL2CPP/libil2cpp/runtime.h",
                "Il2CppOutputProject/IL2CPP/external/baselib/header.h",
                "Data/metadata.dat",
                "Pods/previous-build",
            )
            for name in files:
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name, encoding="utf-8")
            lean, full = root / "lean", root / "full"
            stage_project(source, lean, lean=True)
            stage_project(source, full, lean=False)
            self.assertEqual({p.relative_to(lean).as_posix() for p in lean.rglob("*") if p.is_file()},
                             set(files) - {files[0], files[2], files[-1]})
            self.assertEqual({p.relative_to(full).as_posix() for p in full.rglob("*") if p.is_file()},
                             set(files) - {files[-1]})
            self.assertTrue(all((source / name).is_file() for name in files))

    def test_append_is_explicit_and_failed_export_stays_marked_incomplete(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            settings = project / "ProjectSettings"
            settings.mkdir()
            (settings / "ProjectVersion.txt").touch()
            output = project / "export"
            args = Namespace(project=project, output=output, log=None, unity="editor", jobs=2,
                             append=True, execute_method=None)
            with patch("darwinless.executable", return_value=Path("editor")), patch(
                "darwinless.subprocess.run"
            ) as run:
                def success(*_args, **_kwargs):
                    for subdir in ("Unity-iPhone.xcodeproj", "Source/il2cppOutput", "IL2CPP/libil2cpp"):
                        (output / subdir).mkdir(parents=True, exist_ok=True)
                    (output / "Unity-iPhone.xcodeproj/project.pbxproj").touch()
                    return Namespace(returncode=0)

                run.side_effect = success
                export(args)
                self.assertIn("DarwinlessExport.Export", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["env"]["DARWINLESS_EXPORT_APPEND"], "0")
                self.assertEqual(run.call_args.kwargs["env"]["DARWINLESS_EXPORT_PATH"], str(output.resolve()))
                self.assertEqual(run.call_args.args[0][-4:],
                                 ["-job-worker-count", "2", "-refreshImportMode", "InProcess"])
                export(args)
                self.assertEqual(run.call_args.kwargs["env"]["DARWINLESS_EXPORT_APPEND"], "1")
                self.assertFalse(incomplete_marker(output).exists())
                legacy = project / "Assets" / "Editor" / "UnityIosExport.cs"
                legacy.parent.mkdir(parents=True)
                legacy.touch()
                export(args)
                self.assertIn("UnityIosExport.Export", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["env"]["UNITY_IOS_EXPORT_APPEND"], "1")
                legacy.with_name("DarwinlessExport.cs").touch()
                export(args)
                self.assertIn("DarwinlessExport.Export", run.call_args.args[0])
                with reserve_export(output), self.assertRaisesRegex(ValueError, "Could not acquire the export lock"):
                    export(args)
                run.side_effect = None
                run.return_value = Namespace(returncode=1)
                with self.assertRaisesRegex(ValueError, "Unity export failed with exit code 1"):
                    export(args)
                self.assertTrue(incomplete_marker(output).is_file())

    def test_patches_unity_build_phase_and_embeds_launch_images(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            pbx = project / "Unity-iPhone.xcodeproj" / "project.pbxproj"
            pbx.parent.mkdir()
            pbx.write_text(
                'shellScript = "il2cpp --generatedcppdir=source libGameAssembly.a";\n'
                'shellPath = /bin/sh;\n'
                'buildSettings = {\n'
                '    STRIP_INSTALLED_PRODUCT = YES;\n'
                '};\n'
                '000000000000000000000001 /* LaunchScreen-iPhone.storyboard in Resources */,\n',
                encoding="utf-8",
            )
            put_plist(project / "Info.plist", "net.example.game", "Game", "APPL",
                      UILaunchStoryboardName="LaunchScreen-iPhone")
            for device in ("iPhone", "iPad"):
                (project / f"{device}.png").write_bytes(b"example")
                (project / f"LaunchScreen-{device}.storyboard").write_text(
                    f'<document><imageView image="{device}.png"/></document>', encoding="utf-8"
                )
            archives = [project / name for name in ("libGameAssembly.a", "il2cpp.a")]
            for archive in archives:
                archive.write_bytes(b"archive")

            prepare_project(project, archives, "15.0", launch_images=True)
            settings = pbx.read_text(encoding="utf-8")
            self.assertIn("shellPath = /bin/bash;", settings)
            self.assertIn("STRIP_INSTALLED_PRODUCT = NO;", settings)
            self.assertNotIn("--generatedcppdir=", settings)
            self.assertNotIn("LaunchScreen-iPhone.storyboard in Resources", settings)
            for archive in archives:
                self.assertEqual((project / "LinuxIL2CPP" / archive.name).read_bytes(), b"archive")
            info = plistlib.loads((project / "Info.plist").read_bytes())
            self.assertEqual(info["CFBundleIdentifier"], "net.example.game")
            self.assertEqual(info["UILaunchScreen"]["UIImageName"], "UnityLaunchImage")
            self.assertNotIn("UILaunchStoryboardName", info)
            path = (
                project / "Unity-iPhone" / "Images.xcassets"
                / "UnityLaunchImage.imageset" / "Contents.json"
            )
            self.assertEqual([i["idiom"] for i in json.loads(path.read_bytes())["images"]],
                             ["universal", "ipad"])


@unittest.skipUnless(
    sys.platform == "linux" and all(shutil.which(tool) for tool in ("clang", "clang++", "llvm-ar", "ccache")),
    "Clang, llvm-ar, and ccache are required.",
)
class CompilerCacheTests(unittest.TestCase):
    def test_rebuild_hits_cache_and_changed_header_recompiles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            include = root / "Source/il2cppOutput"
            include.mkdir(parents=True)
            header = include / "value.h"
            header.write_text("#define VALUE 7\n", encoding="utf-8")
            (include / "generated.cpp").write_text(
                '#include "value.h"\nint answer() { return VALUE; }\n', encoding="utf-8"
            )
            for name in ("libil2cpp/runtime.c", "external/bdwgc/extra/gc.c", "external/xxHash/xxhash.c"):
                path = root / "IL2CPP" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("/* Empty test source. */\n", encoding="utf-8")
            sdk, toolchain = root / "sdk", root / "tools"
            sdk.mkdir()
            toolchain.mkdir()
            for tool in ("clang", "clang++", "llvm-ar"):
                (toolchain / tool).symlink_to(shutil.which(tool))
            ccache = shutil.which("ccache")

            first, second = (
                compile_archives(root, sdk, toolchain, root / name, "15.0", 2,
                                 ccache=ccache, cache_dir=root / "cache")[0]
                for name in ("first", "second")
            )
            counters = (second.parent / "ccache.stats").read_text(encoding="utf-8").splitlines()
            self.assertEqual(counters.count("direct_cache_hit"), 4)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            header.write_text("#define VALUE 19\n", encoding="utf-8")
            third, _ = compile_archives(root, sdk, toolchain, root / "third", "15.0", 2,
                                        ccache=ccache, cache_dir=root / "cache")
            self.assertNotEqual(second.read_bytes(), third.read_bytes())


class PackageTests(unittest.TestCase):
    def test_extension_resolves_its_own_frameworks_and_failure_leaves_existing_ipa(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "Game.app"
            put_plist(app / "Info.plist", "net.example.game", "Game", "APPL")
            (app / "Game").write_bytes(mach_image(2))
            unity = app / "Frameworks/UnityFramework.framework"
            put_plist(unity / "Info.plist", "net.example.unity", "UnityFramework", "FMWK",
                      NSPrincipalClass="UnityFramework")
            (unity / "UnityFramework").write_bytes(mach_image(6))
            data = app / "Data"
            data.mkdir()
            (data / "metadata.dat").write_bytes(b"unity")
            extension = app / "PlugIns/Widget.appex"
            put_plist(extension / "Info.plist", "net.example.game.widget", "Widget", "XPC!")
            (extension / "Widget").write_bytes(mach_image(
                2, libraries=("@rpath/Helper.dylib",), rpaths=("@executable_path/Frameworks",)
            ))
            libraries = extension / "Frameworks"
            libraries.mkdir()
            library = libraries / "Helper.dylib"
            library.write_bytes(mach_image(6))

            output = root / "Game.ipa"
            identifier, images, _ = package(app, output, unity=True)
            self.assertEqual(identifier, "net.example.game")
            self.assertIn("PlugIns/Widget.appex/Widget", images)
            with ZipFile(output) as ipa:
                self.assertIn("Payload/Game.app/PlugIns/Widget.appex/Frameworks/Helper.dylib",
                              ipa.namelist())
            baseline = output.read_bytes()
            library.unlink()
            with self.assertRaisesRegex(Invalid, "Could not resolve required dynamic library"):
                package(app, output, unity=True)
            self.assertEqual(output.read_bytes(), baseline)


if __name__ == "__main__":
    unittest.main()
