"""Run-scoped private artifact transport. Credentials exist only in this step."""
import fnmatch
import glob
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

env = os.environ


def check_name(name):
    if not name or name in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise ValueError("Invalid artifact name")
    return name


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def member_parts(name):
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts):
        raise ValueError("Unsafe or nonportable archive path")
    return parts


def files(paths):
    selected, roots = set(), []
    for line in paths.splitlines():
        if not line.strip():
            continue
        path = Path(os.path.abspath(line.strip()))
        if glob.has_magic(str(path.parent)):
            raise ValueError("Only filename globs are supported")
        wildcard = glob.has_magic(path.name)
        base = path if not wildcard and path.is_dir() else path.parent
        roots.append(base)
        for item in base.glob(path.name) if wildcard else [path]:
            if item.is_symlink():
                raise ValueError("Symlink input is not allowed")
            for f in item.rglob("*") if item.is_dir() else [item]:
                if f.is_symlink():
                    raise ValueError("Refusing symlink inside artifact")
                if not f.is_file() or any(p.startswith(".") for p in f.relative_to(base).parts):
                    continue
                if not f.resolve().is_relative_to(base.resolve()):
                    raise ValueError("File leaves artifact root")
                selected.add(f)
    if selected:
        root = Path(os.path.commonpath(roots))
        for f in sorted(selected):
            if f.suffix.lower() in (".key", ".p12", ".pfx", ".jks", ".keystore") or f.name in ("id_rsa", "id_ed25519"):
                raise ValueError("Unexpected key material")
            relative = f.relative_to(root).as_posix()
            member_parts(relative)
            yield f, relative


def require_new_object(params, **kwargs):
    # upload_file does not expose the conditional-write header in ExtraArgs.
    params["IfNoneMatch"] = "*"


def protect_writes(client):
    for operation in ("PutObject", "CompleteMultipartUpload"):
        client.meta.events.register("before-parameter-build.s3." + operation, require_new_object)


def upload(s3, bucket, prefix, tmp):
    name = check_name(env["ARTIFACT_NAME"])
    key = prefix + env["GITHUB_RUN_ATTEMPT"] + "/" + name + ".zip"
    days = int(env["ARTIFACT_DAYS"])
    if days not in (1, 3, 7, 14, 30, 90):
        raise ValueError("Unsupported retention period")
    level = int(env["ARTIFACT_LEVEL"])
    archive = tmp / "artifact.zip"
    method = zipfile.ZIP_DEFLATED if level else zipfile.ZIP_STORED
    with zipfile.ZipFile(archive, "w", method, compresslevel=level) as z:
        for f, relative in files(env["ARTIFACT_PATH"]):
            z.write(f, relative)
        if not z.namelist():
            policy = env["ARTIFACT_MISSING"]
            if policy == "error":
                raise FileNotFoundError("No matching artifact files")
            if policy != "ignore":
                print("::warning::No matching artifact files")
            return
    sha = digest(archive)
    metadata = {"sha256": sha, "revision": env["GITHUB_SHA"]}
    s3.upload_file(str(archive), bucket, key, ExtraArgs={
        "Metadata": metadata, "Tagging": f"retention={days}",
        "ServerSideEncryption": "AES256", "ChecksumAlgorithm": "SHA256",
    })
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("artifact-id=" + key, file=out)
    print(f"Uploaded {key} (sha256 {sha})")


def keys(s3, bucket, prefix):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield item["Key"]


def select(objects, prefix, attempt, name, pattern, exact):
    # A publisher-only retry must use the earlier successful build from this run.
    chosen = {}
    for key in objects:
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)/([^/]+)\.zip", key)
        if not match or int(match[1]) > attempt:
            continue
        label = check_name(match[2])
        if exact and key != exact or name and label != name:
            continue
        if pattern and not fnmatch.fnmatchcase(label, pattern):
            continue
        chosen[label] = max(chosen.get(label, (0, "")), (int(match[1]), key))
    if not chosen:
        raise FileNotFoundError("No matching objects in this workflow run")
    return {label: pair[1] for label, pair in sorted(chosen.items())}


def extract(archive, root, written):
    if root.is_symlink():
        raise ValueError("Refusing symlink extraction root")
    root = root.resolve()
    with zipfile.ZipFile(archive) as z:
        for entry in z.infolist():
            # Producers write regular file entries only.
            if entry.is_dir() or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unexpected archive entry type")
            parts = member_parts(entry.filename)
            target = root.joinpath(*parts)
            if target.resolve() != target or target in written:
                raise ValueError("Linked or duplicate output path")
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(entry) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            written.add(target)


def download(s3, bucket, prefix, tmp):
    name, exact = env["ARTIFACT_NAME"], env["ARTIFACT_ID"]
    pattern = env["ARTIFACT_PATTERN"]
    if not name and not pattern and not exact:
        raise ValueError("An artifact name, key or explicit pattern is required")
    objects = select(keys(s3, bucket, prefix), prefix, int(env["GITHUB_RUN_ATTEMPT"]), name, pattern, exact)
    dest = Path(env["ARTIFACT_PATH"])
    if dest.is_symlink():
        raise ValueError("Refusing symlink destination")
    flat = bool(name or exact or env["ARTIFACT_MERGE"].lower() == "true")
    written = set()
    for label, key in objects.items():
        archive = tmp / "artifact.zip"
        info = s3.head_object(Bucket=bucket, Key=key).get("Metadata") or {}
        if not re.fullmatch(r"[a-f0-9]{64}", info.get("sha256", "")):
            raise ValueError("Missing or invalid SHA-256 metadata")
        if info.get("revision") != env["GITHUB_SHA"]:
            raise ValueError("Artifact revision mismatch")
        s3.download_file(bucket, key, str(archive))
        if digest(archive) != info.get("sha256"):
            raise ValueError("Artifact checksum mismatch")
        extract(archive, dest if flat else dest / label, written)
        print("Verified " + key)


def main():
    sys.path.insert(0, env["ARTIFACT_LIB"])
    import boto3
    from botocore.config import Config
    if not all(env.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")):
        raise ValueError("Missing temporary AWS credentials")
    s3 = boto3.client("s3", region_name=env["ARTIFACT_REGION"],
                      config=Config(retries={"mode": "standard", "max_attempts": 4}))
    protect_writes(s3)
    bucket = env["ARTIFACT_BUCKET"]
    repo = "v1/" + env["GITHUB_REPOSITORY_ID"] + "/"
    prefix = repo + env["GITHUB_RUN_ID"] + "/"
    op = env["ARTIFACT_OP"]
    if op not in ("upload", "download", "check-new"):
        raise ValueError("Invalid artifact operation")
    if op == "check-new":
        # Only used inside the serialized, single-build release workflow.
        # Retry its failed publisher; never rebuild an already stored bundle.
        suffix = "/" + check_name(env["ARTIFACT_NAME"]) + ".zip"
        for key in keys(s3, bucket, repo):
            if key.endswith(suffix):
                raise RuntimeError(f"Bundle already exists, re-run the failed jobs of run {key.split('/')[2]}")
        return
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as folder:
        {"upload": upload, "download": download}[op](s3, bucket, prefix, Path(folder))


if __name__ == "__main__":
    main()
