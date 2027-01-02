from . import hdd_store
from .judge_catalog import ACTIVE_LANGUAGES, PROFILES, canonical_language, CATALOG_ID, CATALOG_DIGEST
from .catalog_migration import migrated_document
import copy
import hashlib
import html
import io
import json
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from .zip_safety import preflight_zip
from pathlib import Path, PurePosixPath
from typing import Literal
from fastapi import APIRouter, Depends, Request, Response
from starlette.concurrency import run_in_threadpool
from pydantic import Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from .auth import current_user
from .config import get_settings
from .db import Access, Blob, Collection, Job, Problem, Revision, SessionLocal, User, WorkingCopy, now, session_dependency
from .domain import authorize, document_hash, fail, ordered_tests, references, validate_document
from .schema import Document, Strict, empty_document, safe_name
from .storage import put_blob, read_blob
from .sandbox import VENDOR
from .folders import owned_folder, place

router = APIRouter(prefix="/api", tags=["packages"])
SOURCE_TYPES = {"cpp14": "cpp.g++14", "cpp17": "cpp.g++17", "cpp20": "cpp.g++20", "cpp23": "cpp.g++23",
    "c99": "c.gcc", "c11": "c.gcc11", "c17": "c.gcc17", "python311": "python.3", "python313": "python.3",
    "python314": "python.3", "python3": "python.3", "pypy3": "python.pypy3", "kotlin": "kotlin", "kotlin24": "kotlin",
    "java8": "java.8", "java17": "java.17", "java21": "java.21", "java25": "java.25", "javascript": "javascript.node",
    "typescript": "typescript", "csharp": "csharp", "go": "go", "rust2024": "rust", "text": "text"}
TAG_NAMES = {"MA": "main", "OK": "accepted", "WA": "wrong-answer", "TL": "time-limit-exceeded", "ML": "memory-limit-exceeded", "PE": "presentation-error", "RE": "runtime-error", "RJ": "rejected", "TO": "time-limit-exceeded-or-accepted", "TM": "time-limit-exceeded-or-memory-limit-exceeded", "NR": "do-not-run"}


def statement_html(doc, language, assets_prefix="../../assets", *, embed_images=False):
    from .statements import effective
    from .statement_images import html_section
    statement = effective(doc,language)
    title = html.escape(statement["name"] or doc["info"]["name"])
    sections = [("문제", "legend"), ("입력", "input"), ("출력", "output"), ("부분 점수", "scoring"), ("인터랙션", "interaction"), ("노트", "notes"), ("해설", "tutorial")]
    body = "".join(f"<section><h2>{label}</h2><div class='copy'>{html_section(statement[key], doc['files'], embed=embed_images)}</div></section>" for label, key in sections if statement[key])
    from .statement_samples import display, public_sample
    for testset in doc["testsets"].values():
        for test in ordered_tests(testset):
            if public_sample(doc, test):
                body += "<section><h2>예제 입력</h2><pre>" + html.escape(display(test, "input")) + "</pre><h2>예제 출력</h2><pre>" + html.escape(display(test, "output")) + "</pre></section>"
                if test.get("description"):
                    body += "<div class='copy'>" + html_section(test["description"], doc["files"], embed=embed_images) + "</div>"
    return f"<!doctype html><html lang='ko'><head><meta charset='utf-8'><title>{title}</title><link rel='stylesheet' href='{assets_prefix}/katex/katex.min.css'><style>body{{font:16px/1.8 sans-serif;max-width:900px;margin:40px auto;padding:0 24px;color:#0f172a}}h1{{text-align:center}}h2{{font-size:18px}}.copy{{white-space:pre-wrap}}pre{{padding:16px;background:#f7f8fd}}</style></head><body><h1>{title}</h1><p>시간 제한 {doc['info']['time_limit_ms']}ms · 메모리 {doc['info']['memory_limit_mb']}MiB</p>{body}<script src='{assets_prefix}/katex/katex.min.js'></script><script src='{assets_prefix}/katex/auto-render.min.js'></script><script>renderMathInElement(document.body,{{delimiters:[{{left:'$$',right:'$$',display:true}},{{left:'$',right:'$',display:false}},{{left:'\\\\[',right:'\\\\]',display:true}},{{left:'\\\\(',right:'\\\\)',display:false}}],throwOnError:false}})</script></body></html>"


def descriptor(job, testsets):
    doc = job.document
    root = ET.Element("problem", {"short-name": doc["info"]["name"], "revision": str(job.revision), "url": f"https://editor.zoj.kr/problems/{job.problem_id}"})
    names = ET.SubElement(root, "names")
    for lang, statement in doc["statements"].items():
        ET.SubElement(names, "name", {"language": lang, "value": statement["name"] or doc["info"]["name"]})
    statements = ET.SubElement(root, "statements")
    for lang in doc["statements"]:
        ET.SubElement(statements, "statement", {"language": lang, "type": "text/html", "path": f"statements/{lang}/statement.html"})
        ET.SubElement(statements, "statement", {"language": lang, "type": "application/x-tex", "path": f"statements/{lang}/statement.tex"})
    judging = ET.SubElement(root, "judging", {"input-file": doc["info"]["input_file"], "output-file": doc["info"]["output_file"]})
    for set_name, tests in testsets.items():
        ts = ET.SubElement(judging, "testset", {"name": set_name})
        for key, value in {"time-limit": doc["info"]["time_limit_ms"], "memory-limit": doc["info"]["memory_limit_mb"] * 1048576, "test-count": len(tests), "input-path-pattern": f"tests/{set_name}/%03d", "answer-path-pattern": f"tests/{set_name}/%03d.a"}.items():
            ET.SubElement(ts, key).text = str(value)
        items = ET.SubElement(ts, "tests")
        for test in tests:
            attrs = {"method": "generated" if test.get("command") else "manual", "sample": str(test["sample"]).lower()}
            if test.get("command"):
                attrs["cmd"] = test["command"]
            if test.get("group"):
                attrs["group"] = test["group"]
            if doc["info"]["points_enabled"]:
                attrs["points"] = str(test.get("points", 0))
            ET.SubElement(items, "test", attrs)
        groups = ET.SubElement(ts, "groups")
        for name, group in doc["testsets"][set_name]["groups"].items():
            ET.SubElement(groups, "group", {"name": name, "points-policy": group["points_policy"].lower().replace("_", "-"), "feedback-policy": group["feedback_policy"].lower(), "dependencies": ",".join(group["dependencies"])})
    solutions = ET.SubElement(root, "solutions")
    for name, source in doc["solutions"].items():
        s = ET.SubElement(solutions, "solution", {"tag": TAG_NAMES[source["tag"]]})
        ET.SubElement(s, "source", {"path": f"solutions/{name}", "type": SOURCE_TYPES[source["language"]]})
        # Editor extension; do not pretend a private descriptor is Polygon syntax.
        extra = ET.SubElement(s, "{https://editor.zoj.kr/schema/v1}expectations")
        for scope, tag in source.get("extra_tags", {}).items():
            ET.SubElement(extra, "{https://editor.zoj.kr/schema/v1}scope", {"testset": scope, "tag": tag})
        for set_name, groups in source.get("group_tags", {}).items():
            for group, tag in groups.items():
                ET.SubElement(extra, "{https://editor.zoj.kr/schema/v1}scope", {"testset": set_name, "group": group, "tag": tag})
    files = ET.SubElement(root, "files")
    for kind in ["source", "resource", "aux", "statement"]:
        category = ET.SubElement(files, {"source": "sources", "resource": "resources", "aux": "aux", "statement": "statement-resources"}[kind])
        for name, source in doc["files"].items():
            if source["kind"] == kind:
                node = ET.SubElement(category, "file", {"path": f"files/{name}", "type": SOURCE_TYPES[source["language"]]})
                metadata = {k:source[k] for k in ("compile_with_solution", "entry_class", "roles", "resource_policy", "attach_to_build") if k in source and source[k] is not None}
                if metadata:
                    ET.SubElement(node, "{https://editor.zoj.kr/schema/v1}metadata").text = json.dumps(metadata)
    assets = ET.SubElement(root, "assets")
    for role in ["checker", "validator", "interactor"]:
        name = doc[role]
        if not name or (role == "interactor" and not doc["info"].get("interactive")):
            continue
        is_standard = name.startswith("std::")
        file_name = "std-" + name.removeprefix("std::") + ".cpp" if is_standard else name
        attrs = {"name": name + ".cpp" if is_standard else name}
        if role == "checker":
            attrs["type"] = "testlib"
        asset = ET.SubElement(assets, role, attrs)
        source = doc["files"].get(name)
        ET.SubElement(asset, "source", {"path": f"files/{file_name}", "type": SOURCE_TYPES[source["language"]] if source else "cpp.g++17"})
        units = doc["validator_tests" if role == "validator" else "checker_tests"] if role != "interactor" else {}
        if units:
            testset = ET.SubElement(asset, "testset")
            ET.SubElement(testset, "test-count").text = str(len(units))
            ET.SubElement(testset, "input-path-pattern").text = f"{role}-tests/%03d"
            if role == "checker":
                ET.SubElement(testset, "output-path-pattern").text = "checker-tests/%03d.o"
                ET.SubElement(testset, "answer-path-pattern").text = "checker-tests/%03d.a"
            tests = ET.SubElement(testset, "tests")
            for unit in units.values():
                attrs = {"verdict": unit["expected"].lower().replace("_", "-")}
                if unit.get("preserve_line_endings"):
                    attrs["preserve-line-endings"] = "true"
                ET.SubElement(tests, "test", attrs)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build_package(job, testsets, report=None):
    from .catalog_migration import require_job_catalog
    require_job_catalog(job)
    if job.options.get("export_format") == "zoj":
        from .zoj_package import build_zoj_package
        return build_zoj_package(job, testsets)
    doc = copy.deepcopy(job.document)
    for name, tests in (testsets.items() if job.options.get("verify", True) or job.options.get("export_format") == "linux" else []):
        doc["testsets"][name]["tests"] = {str(t["index"]): {key: value for key, value in t.items() if key in {"index", "input_sha", "answer_sha", "command", "group", "points", "description", "sample", "statement_input", "statement_output", "verify_statement_io"}} for t in tests}
        doc["testsets"][name]["script"] = ""
    data = get_settings().data_dir
    destination = hdd_store.active(data) / "packages" / (job.id + ".zip")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with hdd_store.package(data, destination) as archive:
        archive.writestr("editor.json", json.dumps({"format": "zoj-editor-v1", "revision": job.revision, "source_document_hash": job.document_hash, "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST, "verified": bool(job.options["verify"]), "document": doc}, ensure_ascii=False))
        archive.writestr("problem.xml", descriptor(job, testsets))
        for sha in references(doc):
            archive.writestr("blobs/" + sha, read_blob(sha))
        for source in [*doc["files"].values(), *doc["solutions"].values()]:
            prefix = "solutions" if source["name"] in doc["solutions"] and doc["solutions"][source["name"]] == source else "files"
            archive.writestr(f"{prefix}/{source['name']}", read_blob(source["sha256"]))
        for set_name, tests in testsets.items():
            for ordinal, test in enumerate(tests, 1):
                prefix = f"tests/{set_name}/{ordinal:03d}"
                archive.writestr(prefix, read_blob(test["input_sha"]))
                archive.writestr(prefix + ".a", read_blob(test["answer_sha"]))
        archive.writestr("files/testlib.h", (VENDOR / "testlib.h").read_bytes())
        archive.writestr("files/TESTLIB-LICENSE", (VENDOR / "LICENSE").read_bytes())
        if doc["checker"].startswith("std::"):
            name = doc["checker"].removeprefix("std::") + ".cpp"
            archive.writestr("files/std-" + name, (VENDOR / name).read_bytes())
        for kind in ["validator", "checker"]:
            for index, test in enumerate(doc[kind + "_tests"].values(), 1):
                archive.writestr(f"{kind}-tests/{index:03d}", read_blob(test["input_sha"]))
                for key, suffix in [("output_sha", ".o"), ("answer_sha", ".a")]:
                    if test.get(key):
                        archive.writestr(f"{kind}-tests/{index:03d}{suffix}", read_blob(test[key]))
        from .rendering import statement_tex
        for lang, statement in doc["statements"].items():
            image_files = {}
            archive.writestr(f"statements/{lang}/statement.html", statement_html(doc, lang))
            archive.writestr(f"statements/{lang}/statement.tex", statement_tex(doc, lang, image_files=image_files, strict_images=False))
            for name, content in image_files.items():
                archive.writestr(f"statements/{lang}/{name}", content)
            archive.writestr(f"statements/{lang}/properties.json", json.dumps(statement, ensure_ascii=False))
        for name, material in doc["materials"].items():
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as zip_material:
                for fname in material["files"]:
                    zip_material.writestr(fname, read_blob(doc["files"][fname]["sha256"]))
                for fname in material["solutions"]:
                    zip_material.writestr(fname, read_blob(doc["solutions"][fname]["sha256"]))
                for set_name in material["testsets"]:
                    for test in testsets[set_name]:
                        zip_material.writestr(f"tests/{set_name}/{test['index']:03d}", read_blob(test["input_sha"]))
                        zip_material.writestr(f"tests/{set_name}/{test['index']:03d}.a", read_blob(test["answer_sha"]))
            archive.writestr(f"materials/{name}.zip", payload.getvalue())
        katex = Path(__file__).resolve().parent.parent / "vendor" / "katex"
        if katex.exists():
            for path in katex.rglob("*"):
                if path.is_file():
                    archive.write(path, "assets/katex/" + str(path.relative_to(katex)))
        archive.writestr("README.txt", "ZOJ Editor problem package\nSources and generated tests; no compiled binaries.\nCompile source files with their declared language.\nAll platform testlib sources retain the upstream MIT license.\n")
        if job.options.get("export_format") == "linux":
            from .linux_package import add
            add(archive, job, report)
    kind = "linux" if job.options.get("export_format") == "linux" else "editor"
    return {"filename": job.problem_id[:8] + f"-r{job.revision}" + ("-linux" if kind == "linux" else "") + ".zip", "format": kind, "size": destination.stat().st_size, "verified": bool(job.options["verify"]), "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST, "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}


def archive_limit_message(limit):
    unit, divisor = ("GiB", 1024 ** 3) if limit >= 1024 ** 3 else ("MiB", 1024 ** 2)
    return f"압축 파일은 {limit / divisor:g}{unit} 이하여야 합니다."


@router.get("/imports/limits")
def import_limits():
    settings = get_settings()
    return {"archive_bytes": settings.max_archive_bytes,
            "entry_bytes": settings.max_upload_bytes,
            "uncompressed_bytes": settings.max_uncompressed_archive_bytes}


def checked_archive(content):
    settings = get_settings()
    source = io.BytesIO(content) if isinstance(content, (bytes, bytearray)) else content
    source.seek(0, io.SEEK_END)
    size = source.tell()
    source.seek(0)
    if size > settings.max_archive_bytes:
        fail("too_large", archive_limit_message(settings.max_archive_bytes), 413)
    archive = None
    try:
        preflight_zip(source, max_entries=15000, max_directory_bytes=15000 * 1024)
        archive = zipfile.ZipFile(source)
        names = set()
        total = 0
        if len(archive.infolist()) > 15000:
            raise ValueError("Too many archive entries")
        for entry in archive.infolist():
            path = PurePosixPath(entry.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in entry.filename or entry.filename in names or stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError("Unsafe archive path")
            names.add(entry.filename)
            if entry.file_size > settings.max_upload_bytes:
                raise ValueError(f"개별 파일은 {settings.max_upload_bytes / 1024**2:g}MiB 이하여야 합니다.")
            total += entry.file_size
            if total > settings.max_uncompressed_archive_bytes:
                raise ValueError("Uncompressed archive limit exceeded")
        return archive
    except (zipfile.BadZipFile, ValueError) as error:
        if archive is not None:
            archive.close()
        fail("invalid_archive", f"문제 패키지를 확인해 주세요: {error}")


def guess_language(name, source_type=""):
    exact = {"c.gcc": "c99", "cpp.g++14": "cpp14", "cpp.g++17": "cpp17", "cpp.g++20": "cpp20", "cpp.g++23": "cpp23",
             "c.gcc11": "c11", "c.gcc17": "c17", "java.21": "java21", "java.25": "java25"}
    if source_type in exact:
        return exact[source_type]
    for extension, language in ((".js", "javascript"), (".ts", "typescript"), (".cs", "csharp"), (".go", "go"), (".rs", "rust2024")):
        if name.endswith(extension):
            return language
    if "pypy" in source_type.lower():
        return "pypy3"
    if "kotlin" in source_type.lower() or name.endswith(".kt"):
        return "kotlin"
    if source_type == "java.8":
        return "java8"
    if "java" in source_type or name.endswith(".java"):
        return "java17"
    if "python" in source_type or name.endswith(".py"):
        return "python311"
    if "20" in source_type:
        return "cpp20"
    if name.endswith(".c"):
        return "c17"
    if name.endswith((".cpp", ".cc", ".cxx")):
        return "cpp17"
    return "text"


def pattern_path(pattern, index):
    try:
        return pattern % index
    except (TypeError, ValueError):
        raise ValueError("Unsupported test path pattern")


def polygon_document(archive, db, problem_id, name, report=None):
    from .polygon_import import restore
    return restore(archive, db, problem_id, name, report)


class ImportInfo(Strict):
    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")


@router.post("/imports", status_code=201)
async def import_package(request: Request, name: str, slug: str, folder_id: str | None = None, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    owned_folder(db, user, folder_id, permission="create_problems")
    db.close()
    values = ImportInfo(name=name, slug=slug)
    settings = get_settings()
    length = request.headers.get("content-length", "")
    if length.isdecimal() and int(length) > settings.max_archive_bytes:
        fail("too_large", archive_limit_message(settings.max_archive_bytes), 413)
    directory = settings.data_dir / "imports"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=directory) as uploaded:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > settings.max_archive_bytes:
                fail("too_large", archive_limit_message(settings.max_archive_bytes), 413)
            await run_in_threadpool(uploaded.write, chunk)
        uploaded.seek(0)
        return await run_in_threadpool(restore_package, uploaded, values, folder_id, user, db)


def restore_package(content, values, folder_id, user, db, *, origin=None):
    # Recheck after receiving the archive, without keeping a transaction open
    # throughout the asynchronous upload.
    owned_folder(db, user, folder_id, permission="create_problems")
    if db.scalar(select(Problem).where(Problem.owner_id == user.id, Problem.slug == values.slug)):
        fail("slug_taken", "같은 이름의 문제가 이미 있습니다.", 409)
    archive = checked_archive(content)
    problem = Problem(owner_id=user.id, slug=values.slug, document=empty_document(values.name))
    db.add(problem)
    db.flush()
    report = {"format": "editor", "warnings": [], "preserved_files": []}
    try:
        manifest_path = next((n for n in archive.namelist() if PurePosixPath(n).name == "editor.json"), None)
        if manifest_path and not origin:
            if archive.getinfo(manifest_path).file_size > 4 * 1024 * 1024:
                raise ValueError("Manifest too large")
            manifest = json.loads(archive.read(manifest_path))
            if manifest.get("format") != "zoj-editor-v1":
                raise ValueError("Unknown editor package version")
            doc = Document.model_validate(manifest["document"]).model_dump()
            prefix = str(PurePosixPath(manifest_path).parent)
            prefix = "" if prefix == "." else prefix + "/"
            for sha in references(doc):
                stored = put_blob(db, problem.id, archive.read(prefix + "blobs/" + sha))
                if stored["sha256"] != sha:
                    raise ValueError("Blob checksum mismatch")
        elif "manifest.json" in archive.namelist():
            report["format"] = "zoj"
            from .zoj_package import restore_editor_snapshot
            doc = restore_editor_snapshot(archive, db, problem.id, transfer=origin is not None,
                                          live_contest=bool(origin and origin.kind == "contest"))
        else:
            report["format"] = "polygon"
            doc = polygon_document(archive, db, problem.id, values.name, report)
        from .test_line_endings import normalize_test_document
        doc = validate_document(db, problem.id, doc)
        problem.document, report["line_endings"] = normalize_test_document(db, problem.id, doc)
        if report["line_endings"]["tests"]:
            report["warnings"].append("가져온 테스트 입력·정답의 텍스트 줄바꿈을 LF로 통일했습니다. 원본 파일은 유지됩니다.")
        if origin:
            origin.problem_id = problem.id
            db.add(origin)
        db.add(Access(problem_id=problem.id, user_id=user.id, role="OWNER"))
        place(db, user, problem.id, folder_id, permission="create_problems")
        db.add(Revision(problem_id=problem.id, number=0, author_id=user.id, message="문제 패키지 가져오기", document=copy.deepcopy(problem.document)))
        db.commit()
    except (ValueError, KeyError, TypeError, AttributeError, ET.ParseError, zipfile.BadZipFile) as error:
        db.rollback()
        fail("invalid_package", f"가져오기 실패: {error}")
    finally:
        archive.close()
    report.update(files=len(problem.document["files"]), solutions=len(problem.document["solutions"]),
                  tests=sum(len(ts["tests"]) for ts in problem.document["testsets"].values()),
                  statement_languages=list(problem.document["statements"]))
    from .import_compatibility import language_plan
    report["zoj_compatibility"] = language_plan(problem.document)
    return {"id": problem.id, "name": problem.document["info"]["name"], "import_report": report,
            "document_hash": document_hash(problem.document)}


class ImportLanguageChange(Strict):
    kind: Literal["solution", "checker"]
    name: str = Field(min_length=1, max_length=200)
    language: str = Field(min_length=1, max_length=20)


class ImportLanguageSettings(Strict):
    document_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    changes: list[ImportLanguageChange] = Field(min_length=1, max_length=400)


@router.post("/problems/{problem_id}/import-language-settings")
def apply_import_languages(problem_id: str, values: ImportLanguageSettings, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    from .import_compatibility import language_plan
    from .permissions import require
    problem, access = authorize(db, problem_id, user)
    for change in values.changes:
        require(access, "edit_solutions" if change.kind == "solution" else "edit_files")
    wc = db.get(WorkingCopy, (problem_id, user.id))
    if (problem.revision != 0 or document_hash(problem.document) != values.document_hash
            or wc and (wc.base_revision != 0 or wc.document != wc.base_document)):
        fail("import_changed", "문제에 새 변경이 있습니다. 문제를 열어 현재 언어 설정을 확인하세요.", 409)
    plan = {(row["kind"], row["name"]): row["to_language"] for row in language_plan(problem.document)["changes"]}
    seen = set()
    doc = copy.deepcopy(problem.document)
    for change in values.changes:
        key = (change.kind, change.name)
        if key in seen or not plan.get(key) or plan[key] != change.language:
            fail("invalid_import_language", "가져오기에서 제안한 언어 설정만 선택할 수 있습니다.")
        seen.add(key)
        doc["solutions" if change.kind == "solution" else "files"][change.name]["language"] = change.language
    doc = validate_document(db, problem_id, doc)
    updated = db.execute(update(Problem).where(Problem.id == problem_id, Problem.revision == 0)
        .values(document=doc, revision=1, updated_at=now()))
    if not updated.rowcount:
        db.rollback()
        fail("import_changed", "문제에 새 변경이 있습니다. 문제를 열어 현재 언어 설정을 확인하세요.", 409)
    if wc:
        updated_wc = db.execute(update(WorkingCopy).where(WorkingCopy.problem_id == problem_id,
            WorkingCopy.user_id == user.id, WorkingCopy.version == wc.version).values(document=doc,
                base_document=doc, base_revision=1, version=wc.version + 1, updated_at=now()))
        if not updated_wc.rowcount:
            db.rollback()
            fail("import_changed", "작업 사본이 변경되었습니다. 문제를 열어 현재 설정을 확인하세요.", 409)
    db.add(Revision(problem_id=problem_id, number=1, author_id=user.id,
        message="ZOJ 채점기 호환 언어 설정", document=copy.deepcopy(doc)))
    db.commit()
    return {"revision": 1, "applied": len(seen)}


@router.get("/problems/{problem_id}/packages/{job_id}")
def download_package(problem_id: str, job_id: str, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user)
    job = db.get(Job, job_id)
    if not job or job.problem_id != problem_id or job.kind != "package" or job.status != "completed" or not job.result.get("package"):
        fail("not_found", "완료된 패키지를 찾을 수 없습니다.", 404)
    from .package_reuse import package_path
    path = package_path(job)
    artifact = copy.deepcopy(job.result["package"])
    filename = artifact["filename"]
    ident = job.id
    db.close()
    if artifact.get("invalid"):
        fail("package_artifact_corrupt", "저장된 패키지를 사용할 수 없습니다. 내보내기를 다시 요청하세요.", 409)
    try:
        content = path.read_bytes()
    except OSError:
        fail("package_artifact_missing", "저장된 패키지 파일을 찾을 수 없습니다. 내보내기를 다시 요청하세요.", 409)
    if len(content) != artifact.get("size") or hashlib.sha256(content).hexdigest() != artifact.get("sha256"):
        from .package_reuse import invalidate_artifact
        with SessionLocal() as integrity_db:
            invalidate_artifact(integrity_db, ident)
            integrity_db.commit()
        fail("package_artifact_corrupt", "저장된 패키지가 손상되었습니다. 내보내기를 다시 요청하세요.", 409)
    return Response(content, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/problems/{problem_id}/rendered/{job_id}/{language}.{format}")
def rendered_file(problem_id: str, job_id: str, language: str, format: str, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user)
    job = db.get(Job, job_id)
    if not job or job.problem_id != problem_id or job.kind != "render" or job.status != "completed" or language not in job.document["statements"] or format not in {"html", "pdf"}:
        fail("not_found", "렌더링 결과를 찾을 수 없습니다.", 404)
    from .archive import materialize
    path = materialize(get_settings().data_dir / "rendered" / job.id / (safe_name(language) + "." + format))
    db.close()
    if not path.is_file():
        fail("not_found", "렌더링에 실패한 파일입니다.", 404)
    return Response(path.read_bytes(), media_type="application/pdf" if format == "pdf" else "text/html", headers={"Content-Disposition": f'attachment; filename="{language}.{format}"', "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'none'"})
