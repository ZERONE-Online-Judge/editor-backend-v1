import base64
import json
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import stat
import time
import threading
from functools import wraps
from uuid import uuid4
from .parallel import execution_budget, check_stopped, memory_budget, memory_required
from .workspace_registry import WorkspaceRegistry
from .taskfs_docker import DockerTaskFilesystem, resolve_helper_image, policy_fingerprint
from .workspace_cleanup import (recover as recover_workspaces, require_ready as require_workspace_ready,
    register_metadata, cleanup_external, workspace_labels, mark_docker_started, block as block_workspaces)
from dataclasses import dataclass
from pathlib import Path
from .config import get_settings
from .db import uid
from .schema import safe_name
from .storage import read_blob
from .execution_protocol import MAX_FILES_BYTES, validate_result, compiler_artifact_budget, BATCH_PROTOCOL, TOOL_KINDS
from .runtime_policy import (JAVA, JAVAC, PYTHON, with_runtime_limits, compilation_plan,
    prepare_compiler_files, execution_environment, compiler_artifact_executable)
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, bundle_profile, profile_for_language, runtime_profile_id, canonical_language

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "testlib"


def safe_output(path, limit):
    if not path.exists():
        return b""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SandboxError("산출물은 일반 파일이어야 합니다.")
        return os.read(fd, limit)
    finally:
        os.close(fd)


class SandboxError(RuntimeError):
    pass


@dataclass
class Program:
    name: str
    language: str
    artifacts: Path
    command: list[str]
    runtime_profile_id: str = ""
    catalog_digest: str = ""


def compile_once(function):
    @wraps(function)
    def wrapped(self, *args, **kwargs):
        source = args[0] if args else kwargs["source"]
        key = (source["name"], source["sha256"], kwargs.get("is_solution", args[2] if len(args) > 2 else False))
        self.check_cancelled()
        with self.compile_lock:
            lock = self.compile_locks.setdefault(key, threading.RLock())
        while not lock.acquire(timeout=.1):
            self.check_cancelled()
        try:
            self.check_cancelled()
            return function(self, *args, **kwargs)
        finally:
            lock.release()
    return wrapped


class Sandbox:
    def __init__(self, check_cancelled=lambda: None, remote_context=None):
        self.settings = get_settings()
        if self.settings.execution_transport == "agent" and not remote_context:
            raise SandboxError("채점 에이전트 실행 문맥이 필요합니다.")
        self.settings.work_dir.mkdir(parents=True, exist_ok=True)
        recover_workspaces(self.settings.work_dir)
        require_workspace_ready(self.settings.work_dir)
        self._workspace_registry = WorkspaceRegistry(self.settings.work_dir)
        self.root = self._workspace_registry.root / ("editor-" + uuid4().hex)
        self._workspace_lease = self._workspace_registry.lease(self.root, "editor")
        self._workspace_lease.__enter__()
        try:
            self.root.mkdir(mode=0o700)
            register_metadata(self.root, self.settings.execution_transport, remote_context)
            def check():
                require_workspace_ready(self.settings.work_dir)
                check_stopped()
                check_cancelled()
            self.check_cancelled = check
            self.compile_lock = threading.RLock()
            self.compile_locks = {}
            self.programs = {}
            self.images = {}
            self.taskfs_helper_image = None
            self.agent_transport = None
            if self.settings.execution_transport == "agent":
                from .agent_transport import AgentTransport
                self.agent_transport = AgentTransport(self, remote_context)
        except BaseException:
            shutil.rmtree(self.root, ignore_errors=True)
            self._workspace_lease.__exit__(None, None, None)
            self._workspace_lease = None
            raise

    def resolve_image(self, label):
        if self.agent_transport:
            return self.agent_transport.context["runtime_revision"]
        if label not in self.images:
            inspected = subprocess.run(["docker", "image", "inspect", label, "--format", "{{.Id}}"], capture_output=True, text=True, timeout=10)
            identifier = inspected.stdout.strip()
            if inspected.returncode or not re.fullmatch(r"sha256:[a-f0-9]{64}", identifier):
                raise SandboxError("격리 실행 이미지를 먼저 빌드하세요: " + label)
            for key, expected in [("zoj.catalog_id", CATALOG_ID), ("zoj.catalog_digest", CATALOG_DIGEST), ("zoj.taskfs.supervisor", "v1")]:
                result = subprocess.run(["docker", "image", "inspect", identifier, "--format", '{{ index .Config.Labels "'+key+'" }}'], capture_output=True, text=True, timeout=10)
                if result.returncode or result.stdout.strip() != expected:
                    raise SandboxError("runtime_catalog_mismatch")
            self.images[label] = identifier
        return self.images[label]

    def taskfs_metadata(self):
        if self.taskfs_helper_image is None:
            self.taskfs_helper_image = resolve_helper_image(self.settings.taskfs_helper_image)
        policy = policy_fingerprint()
        revision = hashlib.sha256(json.dumps({"images":self.images,
            "helper_image":self.taskfs_helper_image,"taskfs_policy":policy,
            "controller":hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},sort_keys=True).encode()).hexdigest()
        return {"taskfs_helper_image_id":self.taskfs_helper_image,
                "taskfs_policy":policy,"execution_revision":revision}

    def close(self):
        if self._workspace_lease is None:
            return
        try:
            if not cleanup_external(self.root):
                raise SandboxError("이전 격리 실행을 정리하지 못했습니다. 정리를 확인한 뒤 다시 실행하세요.")
            if self.root.exists():
                shutil.rmtree(self.root)
        except BaseException:
            block_workspaces(self.settings.work_dir)
            raise
        finally:
            self._workspace_lease.__exit__(None, None, None)
            self._workspace_lease = None

    def new_folder(self):
        path = self.root / uid()
        path.mkdir(mode=0o777)
        path.chmod(0o777)
        return path

    def execute(self, *args, **kwargs):
        role = kwargs.get("tool_kind")
        weighted = (self.agent_transport is not None and role in TOOL_KINDS
                    and (self.settings.preparation_enabled or self.agent_transport.context.get("tool_batch_protocol") == BATCH_PROTOCOL))
        concurrency = self.settings.execution_concurrency
        if weighted and self.settings.preparation_enabled:
            concurrency = self.settings.preparation_slots
        elif weighted and role != "compile":
            concurrency = self.settings.preparation_per_job
        with execution_budget(concurrency, self.check_cancelled):
            if not weighted:
                return self._execute(*args, **kwargs)
            folder = kwargs.get("folder", args[0] if args else None)
            stdin = kwargs.get("stdin", args[2] if len(args) > 2 else b"")
            input_bytes = len(stdin)
            # Reserve before read_bytes/base64/ZIP creates any input copies.
            for path in folder.rglob("*"):
                if path.is_symlink():
                    raise SandboxError("심볼릭 링크는 실행 자료로 사용할 수 없습니다.")
                if path.is_file() and path.name not in {".input", ".editor-job.json"}:
                    input_bytes += path.stat().st_size
            output_bytes = kwargs.get("output_bytes", args[5] if len(args) > 5 else 1048576)
            language = kwargs.get("compile_language")
            artifact_bytes = compiler_artifact_budget(language) if language is not None else 32 * 1024**2
            # The isolated verifier cannot export artifacts on plain runs.
            if self.settings.preparation_enabled and not language and role != "render":
                artifact_bytes = 0
            required = memory_required(input_bytes, output_bytes, artifact_bytes)
            with memory_budget(required, self.check_cancelled):
                return self._execute(*args, **kwargs)

    def _execute(self, folder, command, stdin=b"", cpu_ms=1000, memory_mb=256, output_bytes=1048576, wall_seconds=None, interactive=None, output_file="stdout", image=None, compile_language=None, export_files=None, environment=None, language_profile_id=None, interactor_profile_id=None, tool_kind=None):
        self.check_cancelled()
        config = {"command": command, "cpu_ms": cpu_ms, "memory_mb": memory_mb, "output_bytes": output_bytes,
                  "wall_seconds": wall_seconds or cpu_ms / 1000 * 5 + 3, "output_file": output_file, "compile_language": compile_language, "export_files": export_files or []}
        if environment is not None:
            config["environment"] = environment
        if language_profile_id is not None:
            config["language_profile_id"] = language_profile_id
        if interactor_profile_id is not None:
            config["interactor_profile_id"] = interactor_profile_id
        if interactive:
            config.update(interactive)
        (folder / ".input").write_bytes(stdin)
        config_file = folder / ".editor-job.json"
        config_file.write_text(json.dumps(config))
        config_file.chmod(0o600)
        files = {}
        total = 0
        for path in folder.rglob("*"):
            if path.is_symlink():
                raise SandboxError("심볼릭 링크는 실행 자료로 사용할 수 없습니다.")
            if path.is_file() and path.name != ".editor-job.json":
                total += path.stat().st_size
                if total > MAX_FILES_BYTES:
                    raise SandboxError("한 실행의 입력·소스·리소스 합계는 512MiB 이하여야 합니다.")
                files[str(path.relative_to(folder))] = {"base64": base64.b64encode(path.read_bytes()).decode("ascii"), "executable": bool(path.stat().st_mode & 0o111)}
        if self.agent_transport:
            result = self.agent_transport.execute(config, files, "renderer" if image == self.settings.render_image else "runtime", **({"tool_kind": tool_kind} if tool_kind else {}))
            return self.restore_result(folder, validate_result(result, config), compile_language)
        result = self.run_container(config, files, image, total)
        return self.restore_result(folder, result, compile_language)

    def run_container(self, config, files, image, total):
        """Trusted isolated worker or offline replay only."""
        if self.agent_transport is not None:
            raise SandboxError("실행 환경을 확인할 수 없습니다.")
        name = "editor-run-" + uid()
        compile_language = config["compile_language"]
        output_bytes, memory_mb = config["output_bytes"], config["memory_mb"]
        payload = json.dumps({"config": config, "files": files, **bundle_profile("editor-"+("renderer" if image == self.settings.render_image else "runtime")+"-v2")}).encode()
        # JSON/base64 belongs to the trusted supervisor, not the user process.
        overhead_mb = 256 + (total * 4 + output_bytes * 3) // 1024**2
        taskfs = DockerTaskFilesystem(self.root, name, workspace_labels(self.root),
            helper_image=self.taskfs_metadata()["taskfs_helper_image_id"])
        argv = ["docker", "run", "-i", "--init", "--name", name,
                *(part for key, value in taskfs.labels.items() for part in ("--label", key+"="+value)), "--network=none", "--read-only", "--cap-drop=ALL",
                "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=CHOWN", "--cap-add=KILL", "--cap-add=DAC_OVERRIDE", "--security-opt=no-new-privileges",
                "--pids-limit=128", "--cpus=1", f"--memory={memory_mb + overhead_mb}m", f"--memory-swap={memory_mb + overhead_mb}m",
                "--ulimit", ("nofile=1024:1024" if compile_language == "csharp" else "nofile=256:256"), "--ulimit", "core=0:0"]
        process = None
        try:
            self.check_cancelled()
            mark_docker_started(self.root)
            taskfs.open(self.check_cancelled)
            argv.extend([*taskfs.runtime_mounts(), "--workdir=/work", self.resolve_image(image or self.settings.runner_image)])
            self.check_cancelled()
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + config["wall_seconds"] + 15
            first = True
            while True:
                self.check_cancelled()
                try:
                    stdout, stderr = process.communicate(payload if first else None, timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    if time.monotonic() >= deadline:
                        raise SandboxError("격리 감독 프로세스 응답 시간이 초과되었습니다.")
            try:
                result = json.loads(stdout)
            except (ValueError, UnicodeError):
                state = subprocess.run(["docker", "inspect", name, "--format", "{{.State.OOMKilled}}"], capture_output=True, text=True, timeout=10)
                if state.stdout.strip() == "true":
                    result = {"status": "memory-limit", "cpu_ms": None, "wall_ms": None, "memory_kb": None, "exit_code": 137, "stderr": "컨테이너 OOM으로 자원 계측을 완료하지 못했습니다.", "metrics_available": False}
                else:
                    raise SandboxError("격리 실행 환경 오류: " + stderr[:4096].decode("utf-8", "replace"))
            return validate_result(result, config)
        except subprocess.TimeoutExpired:
            raise SandboxError("격리 감독 프로세스 응답 시간이 초과되었습니다.")
        finally:
            # Cancellation can race Docker's create request. Finish the CLI
            # before looking up the owned actor or releasing its volume.
            try:
                if process is not None and process.poll() is None:
                    try:
                        process.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate(timeout=5)
            finally:
                try:
                    taskfs.close()
                except Exception:
                    block_workspaces(self.settings.work_dir)
                    raise

    def restore_result(self, folder, result, compile_language):
        result["output"] = base64.b64decode(result.pop("output_base64", ""), validate=True)
        artifacts = result.pop("artifacts", {})
        target_root = folder / "run"
        target_root.mkdir(exist_ok=True)
        for relative, encoded in artifacts.items():
            parts = Path(relative).parts
            if not parts or Path(relative).is_absolute() or any(part in {"..", "."} for part in parts):
                raise SandboxError("Invalid artifact path")
            for index, part in enumerate(parts):
                java_class = compile_language is not None and profile_for_language(compile_language)["artifact"] == "classes" and index == len(parts) - 1 and part.endswith('.class')
                if java_class and all(c.isalnum() or c in '_$.' for c in part):
                    continue  # javac creates valid nested-class names with $.
                safe_name(part)
            target = target_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(encoded, validate=True))
            target.chmod(0o755 if compile_language and compiler_artifact_executable(compile_language, relative) else 0o644)
        self.check_cancelled()
        return result

    @compile_once
    def compile(self, source, resources, is_solution=False):
        from .resources import compile_resources
        source = {**source, "language": canonical_language(source["language"])}
        resources = compile_resources(resources, source["language"], is_solution)
        dependencies = [{key: resource.get(key) for key in ("name", "sha256", "kind", "language", "compile_with_solution", "resource_policy")} for resource in resources]
        cache_key = (source["name"], source["sha256"], runtime_profile_id(source["language"]), is_solution,
                     CATALOG_DIGEST, source.get("entry_class"), hashlib.sha256(json.dumps(dependencies, sort_keys=True).encode()).hexdigest())
        with self.compile_lock:
            if cache_key in self.programs:
                return self.programs[cache_key]
        folder = self.new_folder()
        name, language = safe_name(source["name"]), source["language"]
        (folder / name).write_bytes(read_blob(source["sha256"]))
        shutil.copy(VENDOR / "testlib.h", folder / "testlib.h")
        for resource in resources:
            if (resource["kind"] in {"resource", "aux"} or (is_solution and resource.get("compile_with_solution"))) and resource["name"] != name:
                (folder / safe_name(resource["name"])).write_bytes(read_blob(resource["sha256"]))
        profile = profile_for_language(language)
        entrypoint = "Main"
        actual_name = name
        if profile["artifact"] == "classes":
            text = (folder/name).read_text()
            match = re.search(r"public\s+(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)", text)
            classname = match.group(1) if match else Path(name).stem
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", classname):
                raise SandboxError("Java 클래스명을 확인하세요.")
            actual_name = classname + ".java"
            if actual_name != name:
                (folder/actual_name).write_bytes(read_blob(source["sha256"]))
            package = re.search(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", text, re.M)
            entrypoint = source.get("entry_class") or (package.group(1)+"." if package else "")+classname
        def same_family(other):
            if language.startswith("cpp"): return other.startswith("cpp")
            if language in {"c99", "c11", "c17"}: return other in {"c99", "c11", "c17"}
            if profile["artifact"] == "classes": return other.startswith("java")
            if profile["artifact"] == "jar": return other.startswith("kotlin")
            return other == language and language in {"go", "typescript", "csharp"}
        units = [r["name"] for r in resources if is_solution and r.get("compile_with_solution")
                 and r["name"] not in {name, actual_name} and same_family(r["language"])]
        on_disk = compilation_plan(language, folder, source_name=actual_name, entrypoint=entrypoint)
        prepare_compiler_files(on_disk)
        if profile["artifact"] == "directory" and units:
            project = folder/"Main.csproj"
            import html
            project.write_text(project.read_text().replace('</ItemGroup>', ''.join(
                '<Compile Include="'+html.escape(unit, quote=True)+'"/>' for unit in units)+'</ItemGroup>'))
        plan = compilation_plan(language, Path("."), source_name=actual_name, entrypoint=entrypoint)
        argv, cmd = list(plan.compile), list(plan.run)
        if profile["artifact"] == "classes":
            argv.extend(["-d", "."])
        if profile["artifact"] != "directory":
            argv.extend(units)
        if argv:
            result = self.execute(folder, argv, cpu_ms=120000, memory_mb=2048, output_bytes=64*1024*1024,
                                  wall_seconds=180, compile_language=language, tool_kind=None if is_solution else "compile",
                                  environment=execution_environment(language, "/work/run"),
                                  language_profile_id=plan.profile_id)
        else:
            # Interpreted JavaScript has no compiler stage in the approved catalog.
            (folder/"run").mkdir(exist_ok=True)
            result = {"status": "ok", "exit_code": 0}
        if result["status"] != "ok" or result["exit_code"] != 0:
            raise SandboxError(f"{name} 컴파일 실패\n{result['stderr']}\n{result['output'].decode('utf-8', 'replace')[:32768]}")
        for filename in [".output", ".stderr", ".editor-job.json", ".input"]:
            (folder / filename).unlink(missing_ok=True)
        artifacts = folder / "run"
        for resource in resources:
            if resource.get("resource_policy") and resource["name"] != name:
                (folder / resource["name"]).unlink(missing_ok=True)
                (artifacts / resource["name"]).unlink(missing_ok=True)
        for file in folder.iterdir():
            if file.name != "run" and not file.name.startswith(".") and file.is_file():
                shutil.copy2(file, artifacts / file.name)
        program = Program(name, language, artifacts, cmd, runtime_profile_id(language), CATALOG_DIGEST)
        with self.compile_lock:
            self.programs[cache_key] = program
        return program

    def copy_program(self, program, folder):
        if any(file.is_symlink() for file in program.artifacts.rglob("*")):
            raise SandboxError("실행 산출물에 심볼릭 링크가 있습니다.")
        for file in program.artifacts.iterdir():
            if file.is_symlink():
                raise SandboxError("실행 산출물에 심볼릭 링크가 있습니다.")
            if file.is_dir():
                shutil.copytree(file, folder / file.name, symlinks=False)
            elif file.is_file():
                shutil.copy2(file, folder / file.name)

    def run(self, program, stdin=b"", args=(), cpu_ms=1000, memory_mb=256, input_file="stdin", output_file="stdout", files=None, output_bytes=1048576, tool_kind=None):
        if program.runtime_profile_id != runtime_profile_id(program.language) or program.catalog_digest != CATALOG_DIGEST:
            raise SandboxError("runtime_profile_mismatch")
        with tempfile.TemporaryDirectory(dir=self.root, prefix="case-") as scratch:
            folder = Path(scratch)
            self.copy_program(program, folder)
            for name, content in (files or {}).items():
                (folder / safe_name(name)).write_bytes(content)
            if input_file != "stdin":
                (folder / safe_name(input_file)).write_bytes(stdin)
            command = with_runtime_limits(program.command, memory_mb)
            return self.execute(folder, [*command, *args], stdin, cpu_ms, memory_mb, output_bytes, output_file=output_file,
                                  environment=execution_environment(program.language, "/work/run"),
                                  language_profile_id=program.runtime_profile_id, tool_kind=tool_kind)

    def interactive(self, program, actor, stdin, answer=b"", cpu_ms=1000, memory_mb=256, output_bytes=1048576):
        if any(p.runtime_profile_id != runtime_profile_id(p.language) or p.catalog_digest != CATALOG_DIGEST for p in [program, actor]):
            raise SandboxError("runtime_profile_mismatch")
        with tempfile.TemporaryDirectory(dir=self.root, prefix="case-") as scratch:
            folder = Path(scratch)
            solution_dir, interactor_dir = folder / "solution", folder / "interactor"
            solution_dir.mkdir()
            interactor_dir.mkdir()
            self.copy_program(program, solution_dir)
            self.copy_program(actor, interactor_dir)
            (interactor_dir / "input").write_bytes(stdin)
            (interactor_dir / "answer").write_bytes(answer)
            command = with_runtime_limits(program.command, memory_mb)
            return self.execute(folder, command, cpu_ms=cpu_ms, memory_mb=memory_mb, output_bytes=output_bytes,
                environment=execution_environment(program.language, "/work/solution"),
                language_profile_id=program.runtime_profile_id, interactor_profile_id=actor.runtime_profile_id,
                interactive={"interactive": True, "interactor_command": [*with_runtime_limits(actor.command, memory_mb), "input", "transcript", "answer"]})
