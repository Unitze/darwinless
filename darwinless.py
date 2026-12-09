#!/usr/bin/env python3
"""Darwinless — Build Unity IPAs on Linux/Windows WSL."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from gameassembly import compile_archives, find_sources
from ipa import inspect_archive, package
from xcode_project import UNITY_PROJECT, prepare_project


EXPORT_METHOD = "DarwinlessExport.Export"
LEGACY_EXPORT_METHOD = "UnityIosExport.Export"


def executable(program):
    path = shutil.which(program)
    if path is None:
        raise ValueError(f"Executable not found: {program}")
    return Path(path).absolute()


def log_command(command, log, **kwargs):
    print(f"Running {Path(command[0]).name}. Log: {log}", flush=True)
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, **kwargs)
    if result.returncode:
        raise ValueError(f"{Path(command[0]).name} failed with exit code {result.returncode}. Log: {log}")


def validate_export(project):
    if not (project / UNITY_PROJECT / "project.pbxproj").is_file():
        raise ValueError(f"Unity iOS Xcode export not found: {project}")
    find_sources(project)


@contextmanager
def reserve_export(path):
    # Keep the lock outside the export so read-only exports can be built.
    # Keep the original lock name for compatibility with older versions.
    key = sha256(os.fsencode(os.path.normcase(path))).hexdigest()
    user = getattr(os, "getuid", lambda: 0)()
    lock = Path(tempfile.gettempdir()) / f"unity-ios-{user}-{key}.lock"
    with lock.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f"Could not acquire the export lock for {path}.") from error
        yield


def incomplete_marker(output):
    return output.with_name(f".{output.name}.unity-ios-incomplete")


def export(args):
    project = args.project.resolve()
    if args.output.is_symlink():
        raise ValueError("The export destination must not be a symbolic link.")
    output = args.output.resolve()
    log = args.log.resolve() if args.log else output.with_suffix(".unity.log")
    if not (project / "ProjectSettings" / "ProjectVersion.txt").is_file():
        raise ValueError(f"Unity project not found: {project}")
    if log.is_relative_to(output):
        raise ValueError("Place the log file outside the export directory.")
    method = args.execute_method
    if method is None:
        editor = project / "Assets" / "Editor"
        if not (editor / "DarwinlessExport.cs").is_file() and (editor / "UnityIosExport.cs").is_file():
            method = LEGACY_EXPORT_METHOD
        else:
            method = EXPORT_METHOD
    if args.append and method not in (EXPORT_METHOD, LEGACY_EXPORT_METHOD):
        raise ValueError("--append requires the bundled Darwinless exporter.")

    unity = executable(args.unity or os.environ.get("UNITY_EDITOR", "Unity"))
    output.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    with reserve_export(output):
        append = args.append and output.exists()
        if append:
            validate_export(output)
        elif output.exists():
            raise ValueError("Choose a new destination or use --append to update the existing export.")
        append_flag = "1" if append else "0"
        env = os.environ | {
            "DARWINLESS_EXPORT_PATH": str(output),
            "DARWINLESS_EXPORT_APPEND": append_flag,
            # Keep the original variables for existing exporters and custom build methods.
            "UNITY_IOS_EXPORT_PATH": str(output),
            "UNITY_IOS_EXPORT_APPEND": append_flag,
        }
        marker = incomplete_marker(output)
        marker.touch()
        action = "Updating" if append else "Exporting"
        print(f"{action} the Unity iOS Xcode project. Log: {log}", flush=True)
        worker_args = ["-job-worker-count", str(args.jobs)]
        if args.jobs <= 2:
            worker_args += ["-refreshImportMode", "InProcess"]
        status = subprocess.run(
            [unity, "-batchmode", "-nographics", "-quit", "-projectPath", project,
             "-buildTarget", "iOS", "-executeMethod", method, "-logFile", log, *worker_args],
            env=env,
        ).returncode
        if status:
            raise ValueError(f"Unity export failed with exit code {status}. Log: {log}")
        validate_export(output)
        marker.unlink()
    print(output)


def stage_project(source, project, lean):
    omitted = {source: {"xtool", ".bsp", "Pods", "LinuxIL2CPP"}}
    if lean:
        generated, runtime = find_sources(source)
        omitted.setdefault(generated.parent, set()).add(generated.name)
        omitted.setdefault(runtime.parent, set()).add("build")

    def ignore(path, names):
        return omitted.get(Path(path), set()).intersection(names)

    shutil.copytree(source, project, ignore=ignore)


def prepare_xcode(source, project, lean, pod, env):
    stage_project(source, project, lean)
    if not (project / "xtool.yml").is_file() and not (project / "xtool.yaml").is_file():
        (project / "xtool.yml").write_text("version: 1\n", encoding="utf-8")
    if pod:
        command = [pod, "install", f"--project-directory={project}"]
        if os.geteuid() == 0:
            command.append("--allow-root")
        if (project / "Podfile.lock").is_file():
            command.append("--deployment")
        log_command(command, project.parent / "pods.log", cwd=project, env=env)


def show_ipa(output, result):
    identifier, images, warnings = result
    print(f"{output}\nBundle ID: {identifier}. ARM64 Mach-O files: {len(images)}.")
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)


def prepare_inputs(args, source, output):
    work_root = args.work_dir.resolve()
    if output.suffix.lower() != ".ipa" or any(p.is_relative_to(source) for p in (output, work_root)):
        raise ValueError("Specify a .ipa output file and a work directory outside the Xcode export.")
    if incomplete_marker(source).is_file():
        raise ValueError("The Unity export is incomplete. Finish exporting before building.")
    validate_export(source)
    info = plistlib.loads((source / "Info.plist").read_bytes())
    if not isinstance(info, dict):
        raise ValueError("The export's Info.plist must contain a dictionary.")
    target = args.deployment_target or info.get("MinimumOSVersion", "15.0")
    if not isinstance(target, str) or not re.fullmatch(r"\d+(?:\.\d+){0,2}", target):
        raise ValueError("Use a numeric iOS deployment target, such as 15.0.")

    platform = (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "xtool" / "darwin.xtoolsdk" / "Xcode.app" / "Contents" / "Developer"
        / "Platforms" / "iPhoneOS.platform" / "Developer"
    )
    sdk = (args.sdk or platform / "SDKs" / "iPhoneOS.sdk").resolve()
    if not (sdk / "SDKSettings.plist").is_file() and not (sdk / "SDKSettings.json").is_file():
        raise ValueError(f"iPhoneOS SDK not found at {sdk}. Specify an SDK with --sdk.")
    toolchain = args.llvm_bin.resolve() if args.llvm_bin else executable("clang").parent
    for tool in ("clang", "clang++", "llvm-ar"):
        executable(toolchain / tool)
    xtool = executable(args.xtool)
    pod = executable(args.pod) if (source / "Podfile").is_file() else None
    cache_command = None if args.no_ccache else args.ccache or shutil.which("ccache")
    ccache = executable(cache_command) if cache_command else None
    cache_dir = (args.cache_dir or work_root / "ccache").resolve()
    if ccache and cache_dir.is_relative_to(source):
        raise ValueError("Place the ccache directory outside the Xcode export.")

    sdk_tools = args.sdk_tools.resolve() if args.sdk_tools else platform / "usr" / "bin"
    if args.sdk_tools and not sdk_tools.is_dir():
        raise ValueError(f"SDK resource tools directory not found: {sdk_tools}")
    search_path = (sdk_tools, toolchain, os.environ.get("PATH", os.defpath))
    env = os.environ | {
        "PATH": os.pathsep.join(map(str, search_path)),
        "APPIMAGE_EXTRACT_AND_RUN": "1",
        "COCOAPODS_DISABLE_STATS": "true",
        "SchedulerLaneWidth": str(args.link_jobs),
    }

    work_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="build-", dir=work_root))
    project = work / "xcode"
    temporary = work / "tmp"
    temporary.mkdir()
    env["TMPDIR"] = str(temporary)
    print(f"Work directory: {work}", flush=True)
    print(f"Swift Build job limit: {args.link_jobs}", flush=True)

    if args.parallel_setup:
        with ThreadPoolExecutor(max_workers=1) as pool:
            staged = pool.submit(prepare_xcode, source, project, args.lean_xcode_copy, pod, env)
            archives = compile_archives(source, sdk, toolchain, work / "il2cpp", target, args.jobs,
                                        ccache=ccache, cache_dir=cache_dir)
            staged.result()
    else:
        archives = compile_archives(source, sdk, toolchain, work / "il2cpp", target, args.jobs,
                                    ccache=ccache, cache_dir=cache_dir)
        prepare_xcode(source, project, args.lean_xcode_copy, pod, env)
    return project, archives, target, xtool, env


def build(args):
    if sys.platform != "linux":
        raise ValueError("Run the build command on Linux or in WSL. It uses Linux compilers and xtool.")
    source = args.xcode_export.resolve()
    output = args.output.resolve()
    with reserve_export(source):
        project, archives, target, xtool, env = prepare_inputs(args, source, output)
    prepare_project(project, archives, target, args.unity_launch_images)
    log_command(
        [xtool, "dev", "build", "--verbose", "--scheme", args.scheme, "-c", args.configuration],
        project.parent / "xtool.log", cwd=project, env=env,
    )

    installed = project / "xtool" / ".xtool-tmp" / "Install"
    apps = sorted(installed.glob("arm64-apple-ios/*.app"))
    if len(apps) != 1:
        raise ValueError(f"Expected one .app in the xtool ARM64 iOS output at {installed}. Found {len(apps)}.")
    show_ipa(output, package(apps[0], output, unity=True))


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Enter an integer greater than or equal to 1.")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    unity_cmd = commands.add_parser("export", help="Export an Xcode project from Unity")
    unity_cmd.add_argument("project", type=Path)
    unity_cmd.add_argument("output", type=Path)
    unity_cmd.add_argument("--unity", help="Unity Editor executable. Can also be set with UNITY_EDITOR.")
    unity_cmd.add_argument("--execute-method", help=f"Unity export method. Defaults to {EXPORT_METHOD}.")
    unity_cmd.add_argument("--log", type=Path)
    unity_cmd.add_argument("--append", action="store_true", help="Incrementally update an existing Unity export")
    unity_cmd.add_argument("--jobs", type=positive_int, default=2, help="Number of Unity Job System workers")

    build_cmd = commands.add_parser("build", help="Build and validate an IPA from a Unity Xcode export")
    build_cmd.add_argument("xcode_export", type=Path)
    build_cmd.add_argument("output", type=Path)
    build_cmd.add_argument("--work-dir", type=Path, default=Path(".build"))
    build_cmd.add_argument("--sdk", type=Path, help="iPhoneOS SDK for Clang")
    build_cmd.add_argument("--sdk-tools", type=Path, help="Directory containing actool and other SDK tools")
    build_cmd.add_argument("--llvm-bin", type=Path, help="Directory containing clang, clang++, and llvm-ar")
    build_cmd.add_argument("--xtool", default="xtool")
    build_cmd.add_argument("--pod", default="pod")
    build_cmd.add_argument("--scheme", default="Unity-iPhone")
    build_cmd.add_argument("--configuration", choices=("release", "debug"), default="release")
    build_cmd.add_argument("--deployment-target", help="Minimum iOS version for IL2CPP and CocoaPods")
    build_cmd.add_argument("--jobs", type=positive_int, default=2, help="Maximum concurrent IL2CPP compile jobs")
    build_cmd.add_argument("--link-jobs", type=positive_int, default=2, help="Maximum concurrent Swift Build tasks")
    build_cmd.add_argument("--parallel-setup", action="store_true", help="Set up Xcode and CocoaPods while compiling IL2CPP")
    cache = build_cmd.add_mutually_exclusive_group()
    cache.add_argument("--ccache", help="Path to ccache. Defaults to looking it up on PATH.")
    cache.add_argument("--no-ccache", action="store_true", help="Disable compiler caching")
    build_cmd.add_argument("--cache-dir", type=Path, help="ccache directory. Defaults to ccache under --work-dir.")
    build_cmd.add_argument("--lean-xcode-copy", action="store_true",
                           help="Omit generated IL2CPP sources and compilation tools from the Xcode copy")
    build_cmd.add_argument("--unity-launch-images", action="store_true",
                           help="Convert Unity's standard launch storyboards to launch images")

    pack_cmd = commands.add_parser("pack", help="Package an existing Unity app as an IPA")
    pack_cmd.add_argument("app", type=Path)
    pack_cmd.add_argument("output", type=Path)
    inspect_cmd = commands.add_parser("inspect", help="Inspect Unity resources and Mach-O binaries in an IPA")
    inspect_cmd.add_argument("ipa", type=Path)

    args = parser.parse_args()
    try:
        if args.command == "export":
            export(args)
        elif args.command == "build":
            build(args)
        elif args.command == "pack":
            show_ipa(args.output, package(args.app.absolute(), args.output.resolve(), unity=True))
        else:
            show_ipa(args.ipa, inspect_archive(args.ipa, unity=True))
    except (OSError, ValueError, BadZipFile, plistlib.InvalidFileException,
            subprocess.CalledProcessError, ParseError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
