"""Compile Unity IL2CPP sources for ARM64 iOS with Clang."""

from concurrent.futures import ThreadPoolExecutor
import os
import subprocess


def find_sources(project):
    for root in (project / "Il2CppOutputProject", project):
        generated = root / "Source" / "il2cppOutput"
        runtime = root / "IL2CPP" / "libil2cpp"
        if generated.is_dir() and runtime.is_dir():
            return generated, runtime
    raise ValueError("The Unity iOS export must contain IL2CPP and Source/il2cppOutput.")


def compile_archives(project, sdk, toolchain, output, deployment_target, jobs, *, ccache=None, cache_dir=None):
    generated, runtime = find_sources(project)
    il2cpp = runtime.parent
    external = il2cpp / "external"
    gc = external / "bdwgc"
    collector = gc / "extra" / "gc.c"
    suffixes = {".c", ".cc", ".cpp", ".cxx", ".m", ".mm"}
    assembly = sorted(p for p in generated.rglob("*") if p.is_file() and p.suffix in suffixes)
    runtime_sources = sorted(p for p in runtime.rglob("*") if p.is_file() and p.suffix in suffixes)
    runtime_sources.extend(sorted((external / "zlib").glob("*.c")))
    runtime_sources.extend((collector, external / "xxHash" / "xxhash.c"))
    if not assembly or not all(p.is_file() for p in runtime_sources):
        raise ValueError("The generated C++ sources or IL2CPP runtime sources are missing.")

    include_paths = [
        runtime,
        runtime / "pch",
        external / "baselib" / "Include",
        external / "baselib" / "Platforms" / "IOS" / "Include",
        gc / "include",
        gc / "libatomic_ops" / "src",
        external / "mono",
        il2cpp / "libmono" / "config",
        external / "zlib",
        external / "xxHash",
        external / "google" / "sparsehash" / "src",
        runtime / "os" / "ClassLibraryPAL" / "brotli" / "include",
    ]
    common = [
        "-target", f"arm64-apple-ios{deployment_target}", "-isysroot", str(sdk),
        "-O1", "-DRUNTIME_IL2CPP", "-ferror-limit=5",
    ]
    for path in include_paths:
        common.extend(("-I", str(path)))

    output.mkdir()
    log_path = output / "clang.log"
    prefix = [ccache] if ccache else []
    env = None
    if ccache:
        cache_dir = cache_dir or output.parent / "ccache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        stats = output / "ccache.stats"
        env = os.environ | {"CCACHE_DIR": str(cache_dir), "CCACHE_STATSLOG": str(stats)}
        # Check compiler and header contents even when names and timestamps match.
        env.setdefault("CCACHE_COMPILERCHECK", "content")
        env.setdefault("CCACHE_INODECACHE", "true")

    def compile_source(item):
        idx, source = item
        cpp = source.suffix in {".cc", ".cpp", ".cxx", ".mm"}
        compiler = toolchain / ("clang++" if cpp else "clang")
        args = common.copy()
        if cpp:
            # Preserve C# signed integer behavior and IL2CPP's aliasing conversions.
            args.extend(("-std=c++17", "-fwrapv", "-fno-strict-aliasing",
                         "-DBASELIB_INLINE_NAMESPACE=il2cpp_baselib"))
        if source == collector:
            args.extend(("-DGC_THREADS", "-DGC_DARWIN_THREADS", "-DGC_NO_THREAD_REDIRECTS",
                         "-DGC_ENABLE_INCREMENTAL", "-DNO_EXECUTE_PERMISSION", "-DGC_GCJ_SUPPORT",
                         "-DJAVA_FINALIZATION"))
        result = subprocess.run(
            [*prefix, compiler, *args, "-c", source, "-o", output / f"{idx:04d}.o"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            env=env,
        )
        return source, result

    sources = assembly + runtime_sources
    print(f"Compiling {len(sources)} IL2CPP source files with up to {jobs} parallel jobs.", flush=True)
    failures = 0
    with ThreadPoolExecutor(max_workers=jobs) as pool, log_path.open("w", encoding="utf-8") as log:
        for source, result in pool.map(compile_source, enumerate(sources)):
            if result.stdout:
                log.write(f"[{source.relative_to(project)}] ({result.returncode})\n{result.stdout}\n")
            failures += result.returncode != 0
    if failures:
        raise ValueError(f"Failed to compile {failures} IL2CPP source file(s). Log: {log_path}")
    if ccache and stats.is_file():
        counters = stats.read_text(encoding="utf-8").splitlines()
        hits = counters.count("direct_cache_hit") + counters.count("preprocessed_cache_hit")
        print(f"ccache hits: {hits}/{len(sources)}. Log: {stats}", flush=True)

    archives = []
    for name, indices in (
        ("libGameAssembly.a", range(len(assembly))),
        ("il2cpp.a", range(len(assembly), len(sources))),
    ):
        response = output / f"{name}.rsp"
        response.write_text("".join(f"{i:04d}.o\n" for i in indices), encoding="utf-8")
        archive = output / name
        subprocess.run(
            [toolchain / "llvm-ar", "rcs", archive, f"@{response.name}"], cwd=output, check=True
        )
        archives.append(archive)
    return archives
