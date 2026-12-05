# ZOJ catalog runtime policy

The current catalog is `boj-2026-12-v1` (checked 2026-12-05). The Core
`packages/judge-language-catalog/catalog.json` is canonical; Editor's
`app/judge_catalog.py` and `runner/judge_catalog.py` are generated copies.
Do not edit their language arrays or commands independently.

## Active profiles and automatic limits

`T` is the base time in milliseconds and `M` is base memory in MiB.
Explicit testcase limits take precedence over per-language limits. Explicit
language fields take precedence over the formulas below; with automatic
adjustment disabled, unspecified fields use the problem base values.

| Profile | Compiler / runtime | CPU limit (ms) | Memory limit (MiB) |
| --- | --- | --- | --- |
| `c99` | GCC 11.1.0 | `T` | `M` |
| `c11` | GCC 11.1.0 | `T` | `M` |
| `c17` | GCC 11.1.0 | `T` | `M` |
| `cpp14` | G++ 11.1.0 | `T` | `M` |
| `cpp17` | G++ 11.1.0 | `T` | `M` |
| `cpp20` | G++ 11.1.0 | `T` | `M` |
| `cpp23` | G++ 14.2.0 | `T` | `M` |
| `python311` | 3.11.17 | `3T + 2000` | `2M + 32` |
| `python313` | 3.13.1 | `3T + 2000` | `2M + 32` |
| `python314` | 3.14.10 | `3T + 2000` | `2M + 32` |
| `pypy3` | 7.3.17 / Python 3.10.14 | `3T + 2000` | `2M + 128` |
| `java8` | OpenJDK 16.0.1 (Java 8 compatibility) | `2T + 1000` | `2M + 16` |
| `java17` | Temurin JDK 17.0.21.1+2 | `2T + 1000` | `2M + 16` |
| `java21` | Temurin JDK 21.0.12.1+1 | `2T + 1000` | `2M + 16` |
| `java25` | Temurin JDK 25.0.5.1+2 | `2T + 1000` | `2M + 16` |
| `kotlin` | 1.9.10 / OpenJDK 8u472-b08 | `2T + 1000` | `2M + 16` |
| `kotlin24` | 2.4.21 / Temurin JDK 21.0.12.1+1 | `2T + 1000` | `2M + 16` |
| `javascript` | Node.js 16.13.1 | `3T + 2000` | `2M` |
| `typescript` | 4.2.4 / Node.js 16.13.1 | `3T + 2000` | `2M` |
| `csharp` | C# 10 / .NET SDK 6.0.101 | `2T + 1000` | `2M + 16` |
| `go` | 1.25.1 | `T + 2000` | `M + 512` |
| `rust2024` | rustc 1.90.0 | `T` | `M + 16` |

Compiler and run argv are the profile's `compile` and `run` templates.
`runner/runtime_policy.py` expands workspace, source, artifact and entrypoint
paths; it does not select a language by extension after an explicit selection.
C/C++ use the chosen GNU standard and catalog compiler, including GCC11 for
C/C++ through C++20 and GCC14 for C++23. Java8 uses OpenJDK16 with `--release 8`;
Java17/21/25 compile and run on their corresponding JDK. Kotlin1.9 uses the
approved OpenJDK8 substitute, while Kotlin2.4 uses JDK21.

CPython/PyPy retain the catalog `py_compile.compile` command and require an
actual bytecode artifact before accepting successful preparation. JavaScript
runs directly in Node; TypeScript uses the catalog `tsc` command and pinned
offline Node types. C# publishes a self-contained .NET6.0.1 directory with
an offline NuGet feed, C#10 and shared compiler/diagnostic IPC disabled.
Go's private cache helper avoids Isolate inode locks without relaxing syscall
restrictions. Rust/Go compilers receive the required public linker directory;
submitted binaries do not receive that compiler-only mount.

JVM flags include UTF-8, SerialGC, `ActiveProcessorCount=1` and `-Xss512m`.
The approved ZOJ exception is dynamic heap sizing: for sandbox budget `B`,
`Xmx = B - min(ceil(B/2), max(64, ceil(B/4)))` and `Xms = min(32, Xmx)`, in MiB.
Compiler JVM flags use the separate 2048MiB compiler budget. Heap, JVM code,
metadata, stacks and native allocations all count within the sandbox budget.

## Runtime identity and previous records

New requests pin catalog ID, full digest and runtime profile. Compiler, source,
resources and entrypoint also participate in cache identities. Existing
Contest/Problems submissions retain their original IDs, sources and verdicts;
they cannot be replayed or rejudged with replacement toolchains. An old raw
`python313` ID is not evidence of any particular interpreter version.

Editor migrates current project configuration to this catalog without widening
explicit language restrictions. Only `python3` maps to `python311`; C17,
Java17 and `python313` remain independent active profiles. Saved revisions and
past execution evidence are retained. New execution requires current catalog
metadata; a legacy task must not silently run on a new profile.

## Execution and measurements

Online solution verification uses Core's native Isolate judge. Generator,
validator, checker component tests and rendering use the Editor task protocol
and its separate isolated runtime/renderer images. They share the catalog and
resource formulas, but their launcher/resource measurements are not identical.
Each testcase uses a fresh process. Startup, JIT and GC count toward solution
CPU time; compilation, checker work and queue waiting do not. Displayed CPU
time is never divided by a correction. Native Isolate retains its 16MiB
effective memory floor even if a package declares a smaller base limit.

CPU leases restrict each managed call to its assigned CPU before measurement;
they do not isolate a VM from all physical-host workloads. Image IDs,
toolchain versions, catalog digest and executor sources contribute to runtime
registration and compiled-program cache invalidation. Trusted compiler artifacts
retain their separate 32MiB/file budget; the self-contained C# directory allows
128MiB in total. These are not user upload or stdout limits.

Existing dated benchmark snapshots retain their original environment and
sample counts. They are not measurements of these replacement language
versions. The common judging guide distinguishes historical profiles and
current-catalog calibration availability; never invent missing timings.

Before cutover, validate all active profiles, real artifact transfer, verdicts,
resource boundaries and sandbox isolation. Drain nodes, preserve credentials,
slots and VM resource limits, then verify registration and actual jobs before
restoring their prior routing flags. Keep previous images for rollback.
