"""Resource selection shared by local and queued Editor compilation."""


def compile_resources(resources, language, is_solution):
    selected=[]
    for resource in resources:
        policy=resource.get('resource_policy')
        if policy:
            if is_solution and language in policy['languages'] and 'SOLUTION' in policy['targets'] and 'COMPILE' in policy['stages']:
                selected.append(resource)
        elif resource['kind']=='resource' or (resource['kind']=='aux' and resource.get('attach_to_build') is not False) or (is_solution and resource.get('compile_with_solution')):
            selected.append(resource)
    return selected


def tool_files(doc):
    """Omit only known intake sidecars from standard checker snapshots.

    Older imports predate attach_to_build. Preserve changed samples, explicit
    overrides, custom tools and interactive packages including their resources.
    """
    import hashlib
    import json
    from .storage import blob_path

    files = doc["files"]
    marker = files.get("intake-source.json", {})
    if (not (doc.get("checker") or "").startswith("std::") or doc.get("info", {}).get("interactive")
            or marker.get("kind") != "aux" or marker.get("attach_to_build") is not None
            or marker.get("resource_policy") or marker.get("compile_with_solution")):
        return files
    try:
        path = blob_path(marker["sha256"])
        if path.stat().st_size > 8 * 1024**2:
            return files
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != marker["sha256"]:
            return files
        meta = json.loads(content)
        if meta["format"] != "zoj-editor-intake-v1" or not meta["normalized_sha256"]:
            return files
        samples = meta["korean_statement"]["examples"]
        if not isinstance(samples, list):
            return files
        result = files.copy()
        del result["intake-source.json"]
        for index, sample in enumerate(samples, 1):
            for ext, field in (("in", "input"), ("out", "output")):
                name = f"sample-{index:03d}.{ext}"
                record = files.get(name, {})
                if (record.get("kind") == "aux" and record.get("attach_to_build") is None
                        and not record.get("resource_policy") and not record.get("compile_with_solution")
                        and record.get("sha256") == hashlib.sha256(sample[field].encode()).hexdigest()):
                    del result[name]
        return result
    except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError):
        return files
