from . import hdd_store
from .judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST, canonical_language, runtime_profile_id
from .catalog_migration import migrated_document
from .language_limits import exported_limits
"""ZOJ problem ZIP v1 adapter. Do not silently change judging semantics."""
import copy
import hashlib
import json
import mimetypes
import re
import zipfile
from datetime import datetime, timezone
from .config import get_settings
from .domain import fail, references, expanded_tests
from .file_limits import MAX_ZOJ_ARCHIVE_BYTES, file_limit_message
from .schema import Document
from .storage import put_blob, read_blob
from .sandbox import VENDOR
from .invocation_scope import selected_testsets
from .validators import validator_names
from .zoj_subtasks import export_subtasks


def statement_language_code(value):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,99}", value):
        raise ValueError("ZOJ 지문 언어는 영문 언어 코드로 지정하세요.")
    aliases = {"korean": "ko", "english": "en", "japanese": "ja", "chinese": "zh", "russian": "ru",
               "german": "de", "french": "fr", "spanish": "es", "portuguese": "pt"}
    parts = aliases.get(value.lower(), value).replace("_", "-").split("-")
    return "-".join([parts[0].lower(), *(
        part.title() if len(part) == 4 and part.isalpha()
        else part.upper() if len(part) == 2 and part.isalpha()
        else part.lower() for part in parts[1:])])


def check_compatibility(doc, options):
    from .judge_bridge import interactor_issues
    issues = interactor_issues(doc)
    info = doc["info"]
    if not doc["checker"]:
        issues.append("ZOJ에서 사용할 checker를 선택하세요.")
    if "editor-project.json" in doc["files"] or "editor-project.json" in doc["solutions"]:
        issues.append("editor-project.json은 ZOJ 작업 자료용 파일명입니다. 파일명을 바꾸세요.")
    if info["input_file"] != "stdin" or info["output_file"] != "stdout":
        issues.append("파일 입출력 대신 표준 입출력을 선택하세요.")
    if info["points_enabled"]:
        selected = selected_testsets(doc, options, "package")
        batches = [[(name, test) for name in selected for test in expanded_tests(doc["testsets"][name])]] if options.get("testsets") is not None else [
            [(name, test) for test in expanded_tests(doc["testsets"][name])] for name in selected]
        for batch in batches:
            if batch:
                try:
                    export_subtasks(doc, [(name, test, order) for order, (name, test) in enumerate(batch, 1)])
                except ValueError as error:
                    issues.append(str(error))
    if not 100 <= info["time_limit_ms"] <= 15000 or not 4 <= info["memory_limit_mb"] <= 1024:
        issues.append("ZOJ 기본 제한 범위는 시간 100~15,000ms, 메모리 4~1,024MiB입니다.")
    unsupported_extra_validators = [name for name in validator_names(doc) if name != doc["validator"]]
    unsupported_solution_files = [name for name, source in doc["files"].items() if source.get("compile_with_solution")]
    if unsupported_extra_validators:
        issues.append(
            f"추가 Validator({', '.join(unsupported_extra_validators)})는 ZOJ 문제 ZIP에서 지원하지 않습니다. "
            "‘Validator > 추가 Validator’에서 불필요한 선택만 해제하거나, 필요한 검사를 기본 Validator 코드에 통합해 다시 검증하세요. "
            "변경 후 저장·커밋하세요."
        )
    if unsupported_solution_files:
        issues.append(
            f"풀이 결합 파일({', '.join(unsupported_solution_files)})은 ZOJ 문제 ZIP에서 지원하지 않습니다. "
            "‘파일·리소스 > 파일 편집 > 풀이와 함께 컴파일 (grader)’에서 불필요한 설정만 해제하세요. "
            "필수 grader라면 해제하지 말고 독립 실행 가능한 풀이 구성으로 조정해 다시 검증한 뒤 저장·커밋하세요."
        )
    if any(f.get("resource_policy") for f in doc["files"].values()):
        issues.append("언어·대상별 리소스 정책은 Editor 또는 재현용 패키지로 내보내세요. ZOJ 문제 ZIP은 이 컴파일 정책을 지원하지 않습니다.")
    checker = doc["files"].get(doc["checker"])
    if checker and canonical_language(checker["language"]) not in ACTIVE_LANGUAGES:
        issues.append("ZOJ checker는 현재 지원 언어로 작성한 소스가 필요합니다.")
    if options["statement_language"] not in doc["statements"]:
        issues.append("내보낼 지문 언어를 선택하세요.")
    try:
        codes = [statement_language_code(name) for name in doc["statements"]]
        if len(set(codes)) != len(codes):
            issues.append("같은 언어 코드에 해당하는 지문이 여러 개입니다. 언어를 정리한 뒤 내보내세요.")
    except ValueError as error:
        issues.append(str(error))
    if issues:
        fail("zoj_incompatible", " ".join(issues), 400, issues=issues,
             unsupported_extra_validators=unsupported_extra_validators,
             unsupported_solution_files=unsupported_solution_files)


def build_zoj_package(job, testsets):
    from .catalog_migration import require_job_catalog
    require_job_catalog(job)
    check_compatibility(job.document, job.options)
    settings = get_settings()
    selected = selected_testsets(job.document, job.options, "package") if job.options.get("testsets") is not None else [job.options["testset"]]
    if any(name not in testsets for name in selected):
        raise ValueError("선택한 테스트 세트의 준비 결과가 없습니다.")
    if not any(testsets.get(name) for name in selected):
        raise ValueError("ZOJ에 활성화할 테스트 세트에는 입력·정답이 있어야 합니다.")
    doc = copy.deepcopy(job.document)
    for name, tests in testsets.items():
        doc["testsets"][name]["script"] = ""
        doc["testsets"][name]["tests"] = {str(t["index"]): {k: v for k, v in t.items() if k in {"index", "input_sha", "answer_sha", "command", "group", "points", "description", "sample", "statement_input", "statement_output", "verify_statement_io"}} for t in tests}
    data = settings.data_dir
    destination = hdd_store.active(data) / "packages" / (job.id + ".zip")
    destination.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"format": "zoj-problem", "version": 1, "problem": {}, "assets": [], "testcase_sets": [], "files": []}
    mappings = {}
    from .statement_images import editorial_only, rewrite as rewrite_images
    private_images = editorial_only(doc, sample_notes=[test.get("description", "") for name in selected
        for test in testsets[name] if test.get("sample")])
    created = datetime.now(timezone.utc).isoformat()
    total = 0
    with hdd_store.package(data, destination) as archive:
        def file(path, content):
            nonlocal total
            sha = hashlib.sha256(content).hexdigest()
            if sha in mappings:
                return mappings[sha]
            total += len(content)
            if len(content) > settings.max_upload_bytes:
                raise ValueError(file_limit_message(settings.max_upload_bytes))
            if total > 2 * 1024**3 or len(manifest["files"]) >= 19998:
                raise ValueError("ZOJ 패키지의 파일 크기·개수 한도를 초과했습니다.")
            archive.writestr(path, content)
            manifest["files"].append({"path": path, "size": len(content), "sha256": sha})
            mappings[sha] = path
            return path
        def asset(name, content, category, language=None):
            index = len(manifest["assets"]) + 1
            if index > 10000:
                raise ValueError("ZOJ 패키지의 첨부 파일 한도를 초과했습니다.")
            path = file(f"assets/{index:05d}/{name}", content)
            identifier = f"asset-{index}"
            manifest["assets"].append({"id": identifier, "file": path, "original_filename": name,
                "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream", "category": category,
                "asset_status": "active", "created_at": created, **({"source_language": canonical_language(language), "runtime_profile_id": runtime_profile_id(canonical_language(language))} if language else {})})
            return identifier
        images = {}
        generators = {t.get("command", "").split()[0] for tests in testsets.values() for t in tests if t.get("command")}
        for name, source in doc["files"].items():
            role = next((role for role in ("checker", "validator", "interactor") if doc[role] == name and (role != "interactor" or doc["info"]["interactive"])), None)
            if role:
                category = "package-files/" + role
            elif name in generators:
                category = "package-files/generator"
            else:
                category = ("editorial-assets" if name in private_images else "assets") if source["kind"] == "statement" else "package-files/package-resource"
            aid = asset(name, read_blob(source["sha256"]), category, source["language"] if role in {"checker", "interactor"} else None)
            if source["kind"] == "statement":
                images[name] = "asset://" + aid
        if doc["checker"].startswith("std::"):
            name = doc["checker"].removeprefix("std::") + ".cpp"
            asset("std-" + name, (VENDOR / name).read_bytes(), "package-files/checker", "cpp17")
        asset("testlib.h", (VENDOR / "testlib.h").read_bytes(), "package-files/package-resource")
        asset("TESTLIB-LICENSE", (VENDOR / "LICENSE").read_bytes(), "package-files/package-resource")
        status = {"MA": "accepted", "OK": "accepted", "WA": "wrong_answer", "TL": "time_limit_exceeded", "ML": "memory_limit_exceeded"}
        for name, solution in doc["solutions"].items():
            content = read_blob(solution["sha256"])
            if solution["tag"] == "MA":
                asset(name, content, "package-files/main-solution")
            category = "verification-solutions/" + status[solution["tag"]] if solution["tag"] in status else "package-files/wrong-solution"
            from .judge_bridge import LANGUAGES
            asset(name, content, category, LANGUAGES.get(solution["language"]))
        examples = []
        count = 0
        batches = [(True, [(name, test) for name in selected for test in testsets[name]])] if job.options.get("testsets") is not None else [
            (name == job.options["testset"], [(name, test) for test in tests]) for name, tests in testsets.items()]
        for version, (active, tests) in enumerate(batches, 1):
            cases = []
            scoring_entries = []
            for ordinal, (set_name, test) in enumerate(tests, 1):
                count += 1
                if count > 10000:
                    raise ValueError("ZOJ 패키지는 전체 테스트 10,000개까지 지원합니다.")
                inp, out = read_blob(test["input_sha"]), read_blob(test["answer_sha"])
                order = ordinal if job.options.get("testsets") is not None or doc["testsets"][set_name].get("order") else test["index"]
                scoring_entries.append((set_name, test, order))
                path = f"testcases/v{version}/{order:05d}"
                cases.append({"display_order": order, "input": file(path + ".in", inp), "output": file(path + ".out", out),
                    "time_limit_ms_override": None, "memory_limit_mb_override": None})
                if active and test["sample"]:
                    from .statement_samples import display, public_sample
                    if not public_sample(doc, test):
                        raise ValueError("인터랙티브 예제에는 공개할 지문 표시용 입력과 출력을 모두 지정하세요.")
                    examples.append({"input": display(test, "input"), "output": display(test, "output"),
                        "note": rewrite_images(test["description"], doc["files"], images)})
            testset = {"version": version, "is_active": active, "testcases": cases}
            if cases and doc["info"]["points_enabled"]:
                testset["subtasks"] = export_subtasks(doc, scoring_entries)
            manifest["testcase_sets"].append(testset)
        for sha in references(doc) | references(job.document):
            if sha not in mappings:
                asset("blob-" + sha + ".bin", read_blob(sha), "package-files/package-resource")
        # The source snapshot preserves Editor-only metadata for reimport.
        snapshot = {"format": "zoj-editor-source-v1", "verified": bool(job.options["verify"]), "document": doc, "source_document": job.document,
                    "revision": job.revision, "document_hash": job.document_hash, "blobs": dict(mappings)}
        encoded_snapshot = json.dumps(snapshot, ensure_ascii=False).encode()
        if len(encoded_snapshot) > settings.max_upload_bytes:
            raise ValueError(f"Editor 작업 자료가 개별 파일 {settings.max_upload_bytes / 1024**2:g}MiB 한도를 초과했습니다.")
        # The snapshot includes editorials and solution metadata; it is never a
        # public statement attachment, even when some statements are published.
        asset("editor-project.json", encoded_snapshot, "package-files/package-resource")
        default_language = job.options["statement_language"]
        from .statements import effective
        effective_statements={name:effective(doc,name) for name in doc["statements"]}
        statement = effective_statements[default_language]
        def rewrite(text):
            return rewrite_images(text, doc["files"], images)
        def statement_text(item):
            meta = {"inputDescription": rewrite(item["input"]), "outputDescription": rewrite(item["output"]),
                    "note": rewrite(item["notes"]), "examples": examples}
            body = [rewrite(item["legend"])]
            body += [f"\n\n### {title}\n\n" + rewrite(item[key]) for title, key in
                     (("부분 점수", "scoring"), ("인터랙션", "interaction")) if item.get(key)]
            return "<!--ZOJ_META:" + json.dumps(meta, ensure_ascii=False).replace("-->", "\\u002d\\u002d>") + "-->\n" + "".join(body)
        manifest["problem"] = {"problem_code": "A", "title": statement["name"] or doc["info"]["name"],
            "statement": statement_text(statement), "editorial": rewrite(statement["tutorial"]), "time_limit_ms": doc["info"]["time_limit_ms"],
            "memory_limit_mb": doc["info"]["memory_limit_mb"], "allowed_languages": list(ACTIVE_LANGUAGES), "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST, "language_resource_limits": exported_limits(doc.get("language_resource_limits")), "display_order": 1}
        # Expose translations through ZOJ's native fields, separate from the
        # private Editor snapshot. Single-language Korean archives stay unchanged.
        language_codes = {name: statement_language_code(name) for name in doc["statements"]}
        if len(doc["statements"]) > 1 or language_codes[default_language] != "ko":
            manifest["problem"].update(default_statement_language=language_codes[default_language],
                statement_translations={language_codes[name]: {"title": item["name"] or doc["info"]["name"], "statement": statement_text(item)}
                    for name, item in effective_statements.items() if name != default_language and item["legend"].strip()},
                editorial_translations={language_codes[name]: rewrite(item["tutorial"])
                    for name, item in effective_statements.items() if name != default_language and item["tutorial"].strip()})
        encoded = json.dumps(manifest, ensure_ascii=False).encode()
        if len(encoded) > 8 * 1048576 or total + len(encoded) > 2 * 1024**3:
            raise ValueError("ZOJ 문제 메타데이터의 크기 한도를 초과했습니다.")
        archive.writestr("manifest.json", encoded)
    size = destination.stat().st_size
    limit = min(settings.max_archive_bytes, MAX_ZOJ_ARCHIVE_BYTES)
    if size > limit:
        destination.unlink()
        from .packages import archive_limit_message
        raise ValueError(archive_limit_message(limit))
    with destination.open("rb") as source:
        checksum = hashlib.file_digest(source, "sha256").hexdigest()
    return {"filename": job.problem_id[:8] + f"-r{job.revision}.zoj.zip", "format": "zoj", "size": size,
        "verified": bool(job.options["verify"]), "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST, "sha256": checksum,
        "testset": job.options["testset"], "testsets": selected, "statement_language": job.options["statement_language"]}


def restore_editor_snapshot(archive, db, problem_id, *, live_contest=False, transfer=False):
    manifest = json.loads(archive.read("manifest.json"))
    if manifest.get("format") != "zoj-problem" or manifest.get("version") != 1:
        raise ValueError("지원하지 않는 ZOJ ZIP 버전입니다.")
    for item in manifest["files"]:
        content = archive.read(item["path"])
        if len(content) != item["size"] or hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise ValueError("ZOJ ZIP 파일 무결성 검사가 실패했습니다.")
    item = next((a for a in manifest["assets"] if a["original_filename"] == "editor-project.json" and a["category"] in {"assets", "package-files/package-resource"}), None)
    if live_contest or (transfer and not item):
        from .native_editor import editor_snapshot
        old = json.loads(archive.read(item["file"])) if item else None
        if item:
            manifest["assets"].remove(item)
        payloads = {entry["path"]: entry for entry in manifest["files"]}
        # Contest can change tests and statements after the original export.
        # Treat only blobs from the archive as files, never inline manifest data.
        known = set(payloads)
        snapshot = editor_snapshot(manifest, old, payloads, 0)
        doc = Document.model_validate(migrated_document(snapshot["document"])).model_dump()
        for sha in references(doc):
            path = snapshot["blobs"][sha]
            content = archive.read(path) if path in known else payloads[path]["bytes"]
            if put_blob(db, problem_id, content)["sha256"] != sha:
                raise ValueError("대회 자료의 체크섬이 다릅니다.")
        return doc
    if not item:
        raise ValueError("이 ZOJ ZIP에는 Editor 작업 자료가 없습니다. Editor에서 내보낸 ZOJ ZIP을 선택하세요.")
    snapshot = json.loads(archive.read(item["file"]))
    if snapshot.get("format") != "zoj-editor-source-v1":
        raise ValueError("지원하지 않는 Editor 작업 자료입니다.")
    doc = Document.model_validate(migrated_document(snapshot["document"])).model_dump()
    # Problems serializes snapshots in sorted-key order. Its explicit marker
    # remains stable even when the first alphabetic set contains only samples.
    active = snapshot.get("active_testset")
    if transfer and active in doc["testsets"]:
        doc["testsets"] = {active: doc["testsets"][active], **doc["testsets"]}
    # ZOJ reexports use new archive paths. Restore by validated content hashes,
    # not the paths from the original Editor export retained in the snapshot.
    file_by_sha = {item["sha256"]: item["path"] for item in manifest["files"]}
    for sha in references(doc):
        path = file_by_sha.get(sha)
        if not path or put_blob(db, problem_id, archive.read(path))["sha256"] != sha:
            raise ValueError("Editor 작업 자료의 체크섬이 다릅니다.")
    return doc
