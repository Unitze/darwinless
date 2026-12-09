"""Inspect IPA contents and iOS Mach-O binaries."""
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import os
import plistlib
import posixpath
import stat
import struct
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


class Invalid(ValueError):
    pass


ARM64 = 0x0100000C
EXECUTE = 2
DYLIB = 6
LOAD_DYLIB = {0xC, 0x80000018, 0x8000001F, 0x20, 0x80000023}
WEAK_DYLIB = 0x80000018


@dataclass
class Mach:
    filetype: int
    subtype: int
    flags: int
    platform: int = 0
    minimum: int = 0
    entry: int | None = None
    install_name: str | None = None
    rpaths: list[str] = field(default_factory=list)
    libraries: list[tuple[int, str]] = field(default_factory=list)
    executable_ranges: list[tuple[int, int]] = field(default_factory=list)
    header_padding: int | None = None
    first_command: int | None = None
    encrypted: bool = False
    signed: bool = False
    cms_signed: bool = False


def unpack(fmt, data, at):
    if at < 0 or at + struct.calcsize(fmt) > len(data):
        raise Invalid("A Mach-O field is outside the file bounds.")
    return struct.unpack_from(fmt, data, at)


def arm_slices(data):
    layout = {
        b'\xca\xfe\xba\xbe': ('>', 'IIIII'),
        b'\xbe\xba\xfe\xca': ('<', 'IIIII'),
        b'\xca\xfe\xba\xbf': ('>', 'IIQQII'),
        b'\xbf\xba\xfe\xca': ('<', 'IIQQII'),
    }.get(data[:4])
    if not layout:
        yield memoryview(data)
        return
    endian, row = layout
    count, = unpack(endian + 'I', data, 4)
    size = struct.calcsize(endian + row)
    if count == 0 or count > (len(data) - 8) // size:
        raise Invalid("Invalid fat Mach-O architecture table.")
    runs = []
    for index in range(count):
        cpu, subtype, start, length, *_ = unpack(endian + row, data, 8 + index * size)
        if start < 8 + count * size or start + length > len(data) or length == 0:
            raise Invalid("Invalid fat Mach-O slice bounds.")
        runs.append((start, start + length, cpu, subtype))
    last = 0
    for start, end, cpu, subtype in sorted(runs):
        if start < last:
            raise Invalid("Fat Mach-O slices overlap.")
        last = end
        if cpu == ARM64:
            arm = memoryview(data)[start:end]
            if unpack('<II', arm, 4) != (cpu, subtype):
                raise Invalid("The fat Mach-O slice does not match its architecture table entry.")
            yield arm


def lc_string(data, at, size, field_start, minimum):
    offset, = unpack('<I', data, at + field_start)
    if not minimum <= offset < size:
        raise Invalid("Invalid string offset in a Mach-O load command.")
    raw = bytes(data[at + offset:at + size])
    if b'\0' not in raw or raw.startswith(b'\0'):
        raise Invalid("Invalid string in a Mach-O load command.")
    return raw.split(b'\0', 1)[0].decode('utf-8')


def parse_mach(data):
    if data[:4] != b'\xcf\xfa\xed\xfe':
        raise Invalid("Expected a little-endian 64-bit Mach-O binary.")
    cpu, subtype, kind, count, cmd_bytes, flags, _ = unpack('<7I', data, 4)
    if cpu != ARM64:
        raise Invalid("An ARM64 slice is required.")
    image = Mach(kind, subtype, flags)
    end = 32 + cmd_bytes
    if end > len(data) or count > cmd_bytes // 8:
        raise Invalid("Invalid Mach-O load command table.")
    at = 32
    first_section = len(data)
    for _ in range(count):
        cmd, size = unpack('<2I', data, at)
        if size < 8 or size % 8 or at + size > end:
            raise Invalid("Invalid Mach-O load command size.")
        if at == 32:
            image.first_command = cmd
        body = data[at:at + size]
        if cmd == 0x19:
            fileoff, filesize, _, initprot, sections = unpack('<QQIII', body, 40)
            if sections > (size - 72) // 80 or fileoff + filesize > len(data):
                raise Invalid("Invalid Mach-O segment bounds.")
            if initprot & 4 and filesize:
                image.executable_ranges.append((fileoff, fileoff + filesize))
            for index in range(sections):
                section_offset, = unpack('<I', body, 72 + index * 80 + 48)
                if section_offset:
                    first_section = min(first_section, section_offset)
        elif cmd == 0x2:
            _, _, string_offset, string_size = unpack('<4I', body, 8)
            if string_size and (string_offset < end or string_offset + string_size > len(data)):
                raise Invalid("The LC_SYMTAB string table is outside its valid file range.")
            if string_size and string_offset % 8:
                raise Invalid(f"The __LINKEDIT string table offset {string_offset:#x} is not 8-byte aligned.")
        elif cmd == 0x32:
            platform, minimum, _, tools = unpack('<4I', body, 8)
            if tools > (size - 24) // 8 or image.platform:
                raise Invalid("Invalid LC_BUILD_VERSION load command.")
            image.platform, image.minimum = platform, minimum
        elif cmd == 0x25 and not image.platform:
            image.platform = 2
            image.minimum, _ = unpack('<II', body, 8)
        elif cmd in {0x21, 0x2C}:
            _, _, cryptid = unpack('<III', body, 8)
            image.encrypted |= cryptid != 0
        elif cmd == 0x80000028:
            if image.entry is not None:
                raise Invalid("Duplicate LC_MAIN load command.")
            image.entry, _ = unpack('<QQ', body, 8)
        elif cmd == 0x8000001C:
            image.rpaths.append(lc_string(data, at, size, 8, 12))
        elif cmd in LOAD_DYLIB or cmd == 0xD:
            name = lc_string(data, at, size, 8, 24)
            if cmd == 0xD:
                image.install_name = name
            else:
                image.libraries.append((cmd, name))
        elif cmd == 0x1D:
            offset, length = unpack('<II', body, 8)
            if offset < end or offset + length > len(data) or length < 12:
                raise Invalid("Invalid LC_CODE_SIGNATURE bounds.")
            magic, blob_len, slots = unpack('>III', data, offset)
            if magic != 0xFADE0CC0 or not 12 <= blob_len <= length or slots > (blob_len - 12) // 8:
                raise Invalid("Invalid code signature SuperBlob.")
            for index in range(slots):
                slot, start = unpack('>II', data, offset + 12 + index * 8)
                if not 12 + slots * 8 <= start <= blob_len - 8:
                    raise Invalid("Invalid code signature slot bounds.")
                _, slot_len = unpack('>II', data, offset + start)
                if not 8 <= slot_len <= blob_len - start:
                    raise Invalid("Invalid code signature slot length.")
                image.cms_signed |= slot == 0x10000 and slot_len > 8
            image.signed = True
        at += size
    if at != end or first_section < end:
        raise Invalid("The load command table conflicts with the section layout.")
    if first_section != len(data):
        image.header_padding = first_section - end
    return image


def plist(data, name, kind=None):
    obj = plistlib.loads(data)
    if not isinstance(obj, dict):
        raise Invalid(f"{name}: The root of Info.plist must be a dictionary.")
    for key in ('CFBundleIdentifier', 'CFBundleExecutable'):
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            raise Invalid(f"{name}: Missing {key}.")
    executable = obj['CFBundleExecutable']
    if executable in ('.', '..') or any(c in executable for c in '/\\:\0'):
        raise Invalid(f"{name}: CFBundleExecutable must be a file name.")
    if kind and obj.get('CFBundlePackageType') not in (None, kind):
        raise Invalid(f"{name}: CFBundlePackageType must be {kind}.")
    return obj


def zip_members(archive):
    files = set()
    names = set()
    for item in archive.infolist():
        name = item.filename.rstrip('/')
        if (not name or any(part in ('', '.', '..') for part in name.split('/')) or
                any(c in name for c in '\\:\0') or item.orig_filename != item.filename or
                stat.S_ISLNK(item.external_attr >> 16)):
            raise Invalid(f"Unsupported archive path: {item.filename!r}")
        if name in names:
            raise Invalid(f"Duplicate path in the archive: {name}")
        names.add(name)
        if not item.is_dir():
            files.add(name)
    return files


def version(number):
    return f"{number >> 16}.{number >> 8 & 0xff}.{number & 0xff}"


def inspect_archive(path, unity=False, unsigned=False):
    with ZipFile(path) as archive:
        files = zip_members(archive)
        parts = {n.split('/')[1] for n in files if n.startswith('Payload/') and n.count('/') >= 2}
        apps = sorted(p for p in parts if p.endswith('.app'))
        if len(apps) != 1:
            raise Invalid("Expected exactly one .app directly under Payload.")
        prefix = f"Payload/{apps[0]}/"
        members = {n[len(prefix):] for n in files if n.startswith(prefix)}

        def read(path):
            if path not in members:
                raise Invalid(f"Missing file in the bundle: {path}")
            return archive.read(prefix + path)

        app = plist(read('Info.plist'), 'Info.plist', 'APPL')
        executable = app['CFBundleExecutable']
        images = {}
        warnings = []
        if any(posixpath.basename(n) == 'embedded.mobileprovision' for n in members):
            if unsigned:
                raise Invalid("The bundle contains a provisioning profile.")
            warnings.append("The IPA contains a provisioning profile.")

        def inspect(name, kind):
            if name in images:
                return images[name]
            data = read(name)
            result = []
            for arm in arm_slices(data):
                image = parse_mach(arm)
                if image.platform != 2 or image.filetype != kind or image.encrypted:
                    raise Invalid(f"{name}: Expected an unencrypted Mach-O binary for an iOS device.")
                if kind == EXECUTE:
                    if not image.entry or not any(start <= image.entry < end
                                                      for start, end in image.executable_ranges):
                        raise Invalid(f"{name}: LC_MAIN must point into an executable segment.")
                    if image.first_command != 0x19:
                        raise Invalid(f"{name}: The first load command must be LC_SEGMENT_64.")
                    load_padding = 24 + ((len(name.encode('utf-8')) + 8) & ~7) + 0x48
                    if not image.signed:
                        load_padding += 0x10
                    if image.header_padding is not None and image.header_padding < load_padding:
                        warnings.append(
                            f"{name}: Header padding is {image.header_padding} bytes. "
                            "Check the re-signing tool's requirements."
                        )
                if kind == DYLIB and not image.install_name:
                    raise Invalid(f"{name}: Missing LC_ID_DYLIB in the dynamic library.")
                if unsigned and image.cms_signed:
                    raise Invalid(f"{name}: The binary has a certificate-based signature.")
                result.append(image)
                if not image.signed:
                    warnings.append(f"{name}: Missing LC_CODE_SIGNATURE. Signing is required on real devices.")
            if not result:
                raise Invalid(f"{name}: Missing ARM64 slice.")
            images[name] = result
            return result

        inspect(executable, EXECUTE)
        extensions = []
        for name in sorted(members):
            if name.endswith('.appex/Info.plist'):
                extension = plist(read(name), name, 'XPC!')
                entry = posixpath.join(posixpath.dirname(name), extension['CFBundleExecutable'])
                inspect(entry, EXECUTE)
                extensions.append(entry)
            elif name.endswith('.framework/Info.plist'):
                framework = plist(read(name), name, 'FMWK')
                inspect(posixpath.join(posixpath.dirname(name), framework['CFBundleExecutable']), DYLIB)
            elif name.endswith('.dylib'):
                inspect(name, DYLIB)

        def expand(value, loader, entry):
            for macro, image in (('@loader_path', loader), ('@executable_path', entry)):
                root = posixpath.dirname(image)
                if value == macro:
                    return root or '.'
                if value.startswith(macro + '/'):
                    return posixpath.normpath(posixpath.join(root, value[len(macro) + 1:]))
            return value

        def system(name):
            return name.startswith(('/System/Library/', '/usr/lib/'))

        reached = set()

        def trace(name, image, entry, inherited, ancestors):
            if name in ancestors:
                return
            reached.add(name)
            rpaths = tuple(dict.fromkeys([*(expand(r, name, entry) for r in image.rpaths), *inherited]))
            for command, dep in image.libraries:
                if system(dep):
                    continue
                if dep.startswith('@rpath/'):
                    paths = [posixpath.normpath(posixpath.join(r, dep[7:])) for r in rpaths]
                elif dep.startswith(('@loader_path/', '@executable_path/')):
                    paths = [expand(dep, name, entry)]
                else:
                    paths = []
                target = next((p for p in paths if p in members or system(p)), None)
                if target is None:
                    if command == WEAK_DYLIB:
                        warnings.append(f"{name}: Could not resolve weakly linked library {dep}.")
                        continue
                    raise Invalid(f"{name}: Could not resolve required dynamic library {dep}.")
                if not system(target):
                    choices = inspect(target, DYLIB)
                    compatible = [child for child in choices if child.subtype & 0xff == 0
                                  or (image.subtype & 0xff != 0 and child.subtype == image.subtype)]
                    if not compatible:
                        raise Invalid(f"{name}: {target} has no compatible ARM64 slice.")
                    for child in compatible:
                        trace(target, child, entry, rpaths, ancestors | {name})

        for image in images[executable]:
            trace(executable, image, executable, (), set())
        main_dependencies = reached.copy()
        for entry in extensions:
            for image in images[entry]:
                trace(entry, image, entry, (), set())
        for name in sorted(set(images) - reached):
            entry = next((e for e in extensions if name.startswith(posixpath.dirname(e) + '/')), executable)
            for image in images[name]:
                for root in images[entry]:
                    trace(name, image, entry, tuple(expand(r, entry, entry) for r in root.rpaths), set())

        if unity:
            unity_framework = 'Frameworks/UnityFramework.framework/UnityFramework'
            if unity_framework not in images or not any(
                n.startswith(('Data/', 'Frameworks/UnityFramework.framework/Data/')) for n in members
            ):
                raise Invalid("Missing UnityFramework or Unity data.")
            framework_info = 'Frameworks/UnityFramework.framework/Info.plist'
            if unity_framework not in main_dependencies and plist(read(framework_info), framework_info).get(
                'NSPrincipalClass'
            ) != 'UnityFramework':
                raise Invalid("UnityFramework must declare NSPrincipalClass for loading through NSBundle.")
        corrupt = archive.testzip()
        if corrupt is not None:
            raise Invalid(f"ZIP CRC mismatch: {corrupt}")
        return app['CFBundleIdentifier'], images, sorted(set(warnings))


def package(app, output, unity=False):
    if not app.is_dir() or app.is_symlink() or app.suffix != '.app':
        raise Invalid("Specify a .app directory to package.")
    if output.suffix.lower() != '.ipa' or output.is_relative_to(app):
        raise Invalid("Specify a .ipa output file outside the .app directory.")
    app_info = plist((app / 'Info.plist').read_bytes(), 'Info.plist', 'APPL')
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(dir=output.parent, prefix=output.stem + '-', suffix='.tmp')
    os.close(fd)
    try:
        with ZipFile(staged, 'w', compression=ZIP_DEFLATED) as archive:
            for source in sorted(app.rglob('*')):
                if source.is_symlink() or source.is_junction():
                    raise Invalid(f"The bundle contains a symbolic link or junction: {source}")
                if source.is_dir():
                    continue
                if not source.is_file():
                    raise Invalid(f"The bundle contains a non-regular file: {source}")
                path = PurePosixPath(source.relative_to(app).as_posix())
                with source.open('rb') as payload:
                    magic = payload.read(4)
                    payload.seek(0)
                    is_exec = path.as_posix() == app_info['CFBundleExecutable'] or magic in {
                        b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf',
                        b'\xbe\xba\xfe\xca', b'\xbf\xba\xfe\xca'
                    }
                    entry = ZipInfo.from_file(source, f"Payload/{app.name}/{path}", strict_timestamps=False)
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | (0o755 if is_exec else 0o644)) << 16
                    entry.compress_type = ZIP_DEFLATED
                    with archive.open(entry, 'w', force_zip64=entry.file_size >= 2**31) as dest:
                        while chunk := payload.read(1024 * 1024):
                            dest.write(chunk)
        result = inspect_archive(staged, unity=unity, unsigned=True)
        os.replace(staged, output)
        return result
    finally:
        Path(staged).unlink(missing_ok=True)
