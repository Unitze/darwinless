"""Prepare a copy of a Unity Xcode project for building on Linux."""

import json
import plistlib
import re
import shutil
from xml.etree import ElementTree


UNITY_PROJECT = "Unity-iPhone.xcodeproj"


def replace_gameassembly(text, archives, project):
    command = re.compile(r'(?P<prefix>\bshellScript\s*=\s*)"(?:[^"\\]|\\.)*"(?=;)')
    phases = [
        hit for hit in command.finditer(text)
        if "--generatedcppdir=" in hit[0] and "libGameAssembly.a" in hit[0]
    ]
    if len(phases) != 1:
        raise ValueError("Expected exactly one Unity GameAssembly build phase.")

    directory = project / "LinuxIL2CPP"
    directory.mkdir()
    commands = ['set -eu', 'mkdir -p "$CONFIGURATION_BUILD_DIR"']
    for archive in archives:
        shutil.copyfile(archive, directory / archive.name)
        commands.append(
            f'cp "$PROJECT_DIR/{directory.name}/{archive.name}" "$CONFIGURATION_BUILD_DIR/{archive.name}"'
        )
    phase = phases[0]
    return text[:phase.start()] + phase["prefix"] + json.dumps("\n".join(commands) + "\n") + text[phase.end():]


def linux_build_settings(text, pods=False):
    controls = {"STRIP_INSTALLED_PRODUCT": "NO", "STRIP_BITCODE_FROM_COPIED_FILES": "NO"}
    if pods:
        controls.update(
            CLANG_ENABLE_EXPLICIT_MODULES="NO", CODE_SIGNING_ALLOWED="NO", CODE_SIGNING_REQUIRED="NO"
        )
    for key in controls:
        text = re.sub(rf"^[ \t]*{key}[ \t]*=[^;\n]+;\n", "", text, flags=re.MULTILINE)
    settings = "".join(f"\n\t\t\t\t{key} = {value};" for key, value in controls.items())
    text = text.replace("buildSettings = {", f"buildSettings = {{{settings}")
    text = text.replace("COPY_PHASE_STRIP = YES;", "COPY_PHASE_STRIP = NO;")
    text = text.replace("GCC_PRECOMPILE_PREFIX_HEADER = YES;", "GCC_PRECOMPILE_PREFIX_HEADER = NO;")
    return text.replace("shellPath = /bin/sh;", "shellPath = /bin/bash;")


def prepare_pods(project, deployment_target):
    pods = project / "Pods" / "Pods.xcodeproj" / "project.pbxproj"
    if not pods.is_file():
        return
    text = pods.read_text(encoding="utf-8")
    text = re.sub(r"\bATTRIBUTES = \(Project,\s*\);", "ATTRIBUTES = ();", text)
    minimum = tuple(map(int, deployment_target.split(".")))

    def adjust(match):
        current = tuple(map(int, match[1].split(".")))
        if current < minimum:
            return f"IPHONEOS_DEPLOYMENT_TARGET = {deployment_target};"
        return match[0]

    text = re.sub(r"\bIPHONEOS_DEPLOYMENT_TARGET = (\d+(?:\.\d+)*);", adjust, text)
    pods.write_text(linux_build_settings(text, pods=True), encoding="utf-8")
    for script in (project / "Pods" / "Target Support Files").rglob("*.sh"):
        body = script.read_text(encoding="utf-8")
        if body.startswith("#!/bin/sh\n") and "set -o pipefail" in body:
            script.write_text(body.replace("#!/bin/sh\n", "#!/bin/bash\n", 1), encoding="utf-8")


def use_unity_launch_images(project, text):
    asset = "UnityLaunchImage"
    images = []
    for device, idiom in (("iPhone", "universal"), ("iPad", "ipad")):
        storyboard = project / f"LaunchScreen-{device}.storyboard"
        if not storyboard.is_file():
            raise ValueError(f"Unity launch storyboard not found: {storyboard}")
        view = ElementTree.parse(storyboard).find(".//imageView[@image]")
        filename = view.attrib["image"] if view is not None else ""
        image = project / filename
        if not filename or image.name != filename or not image.is_file():
            raise ValueError(f"Could not find the launch image referenced by {storyboard}.")
        images.append((image, idiom))

    catalog = project / "Unity-iPhone" / "Images.xcassets" / f"{asset}.imageset"
    catalog.mkdir(parents=True)
    entries = []
    for image, idiom in images:
        filename = f"{idiom}{image.suffix}"
        shutil.copyfile(image, catalog / filename)
        entries.append({"filename": filename, "idiom": idiom, "scale": "1x"})
    contents = {"images": entries, "info": {"author": "xcode", "version": 1}}
    (catalog / "Contents.json").write_text(json.dumps(contents, indent=2) + "\n", encoding="utf-8")

    plist = project / "Info.plist"
    info = plistlib.loads(plist.read_bytes())
    for key in list(info):
        if key == "UILaunchStoryboardName" or key.startswith("UILaunchStoryboardName~"):
            del info[key]
    info["UILaunchScreen"] = {"UIImageName": asset, "UIImageRespectsSafeAreaInsets": False}
    plist.write_bytes(plistlib.dumps(info, sort_keys=False))
    return re.sub(
        r"^[ \t]*[A-F0-9]{24} /\* LaunchScreen-i(?:Phone|Pad)\.storyboard in Resources \*/,\n",
        "", text, flags=re.MULTILINE,
    )


def prepare_project(project, archives, deployment_target, launch_images):
    project_file = project / UNITY_PROJECT / "project.pbxproj"
    text = project_file.read_text(encoding="utf-8")
    text = linux_build_settings(replace_gameassembly(text, archives, project))
    if launch_images:
        text = use_unity_launch_images(project, text)
    project_file.write_text(text, encoding="utf-8")
    prepare_pods(project, deployment_target)
