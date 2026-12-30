"""Standalone, data-only reviewer shipped with the private-repository template."""

import argparse
import base64
import json
import os
import re
from hashlib import sha256
from pathlib import Path

IDENTIFIER = re.compile(r"^[0-9a-f]{32}$")
REVISION = re.compile(r"^[0-9a-f]{64}$")
VERSION = re.compile(r"^(0|[1-9][0-9]{0,6})\.(0|[1-9][0-9]{0,6})\.(0|[1-9][0-9]{0,6})$")
SKILL_ID = re.compile(r"^USR-[0-9]{6,12}$")
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SAFE_LABEL = re.compile(r"[\w .。·-]{1,120}")
PATH_PART = re.compile(r"[\w. -]{1,100}")
SAFE_LINES = {
    "# Overview",
    "# Checklist",
    "## Checklist",
    "# 说明",
    "## 核对清单",
    "- [ ] Review the source description.",
    "- [ ] Preserve the original references.",
    "- [ ] Check the spelling of the title.",
    "- [ ] 核对原始描述。",
    "- [ ] 保留原始引用。",
}
SAFE_DESCRIPTIONS = {"A checklist for reviewing references.", "核对引用信息的清单。"}


def validate(ok, message):
    if not ok:
        raise ValueError(message)


def hashing(raw):
    return sha256(raw).hexdigest()


def valid_path(path):
    validate(isinstance(path, str) and 0 < len(path) <= 240, "Invalid relative file path")
    for part in path.split("/"):
        reserved = re.match(r"(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)", part)
        validate(
            PATH_PART.fullmatch(part)
            and part not in (".", "..")
            and part.casefold() not in {".git", ".gitmodules"}
            and not part.endswith((".", " "))
            and not reserved,
            "Invalid relative file path",
        )


def skill_content(bundle, record):
    incoming = bundle.get("files")
    manifest = bundle.get("manifest")
    validate(
        isinstance(incoming, dict) and "SKILL.md" in incoming and 0 < len(incoming) <= 512,
        "SKILL.md or file manifest is missing",
    )
    validate(
        isinstance(manifest, dict) and manifest.keys() == incoming.keys(),
        "Manifest does not match the file set",
    )
    total, paths, markdown = 0, {}, None
    for path, encoded in incoming.items():
        valid_path(path)
        parts = path.split("/")
        for length in range(1, len(parts) + 1):
            component = "/".join(parts[:length])
            validate(
                paths.setdefault(component.casefold(), component) == component,
                "Case-colliding resource names",
            )
            if length < len(parts):
                validate(component not in incoming, "File and directory collision")
        validate(isinstance(encoded, str), "Invalid attachment encoding")
        raw = base64.b64decode(encoded, validate=True)
        total += len(raw)
        validate(len(raw) <= 4194304 and total <= 16777216, "Snapshot exceeds file limits")
        validate(
            manifest[path] == {"size": len(raw), "sha256": hashing(raw)},
            "File failed content verification",
        )
        if path == "SKILL.md":
            validate(0 < len(raw) <= 262144, "SKILL.md size is invalid")
            markdown = raw.decode("utf-8")
    lines = markdown.splitlines()
    validate(lines and lines[0] == "---" and "---" in lines[1:], "SKILL.md YAML header is missing")
    end = lines.index("---", 1)
    header = "\n".join(lines[1:end])
    slug = record.get("slug")
    validate(
        isinstance(slug, str) and len(slug) <= 64 and SLUG.fullmatch(slug),
        "Invalid Skill directory name",
    )
    name_line = re.search(
        r"""(?m)^name:[ \t]*(?P<quote>["']?)(?P<name>[a-z0-9-]+)(?P=quote)[ \t]*(?:[ \t]#[^\r\n]*)?$""",
        header,
    )
    descriptions = re.findall(r"(?m)^description:[ \t]*([^\r\n]*)", header)
    description = descriptions[0].partition(" #")[0].strip() if len(descriptions) == 1 else ""
    meaningful = bool(
        description and not description.startswith("#") and description.strip("'\" \t")
    )
    if description.startswith(("|", ">")):
        meaningful = bool(re.search(r"(?m)^description:[^\r\n]*\r?\n[ \t]+\S", header))
    validate(
        name_line is not None
        and name_line["name"] == slug
        and meaningful
        and 0 < len(record["description"].strip()) <= 1024,
        "SKILL.md needs matching name and description",
    )
    exact = [f"name: {slug}", f"description: {record['description']}"]
    return (
        len(incoming) == 1
        and lines[1:end] == exact
        and record["description"] in SAFE_DESCRIPTIONS
        and all(not line.strip() or line in SAFE_LINES for line in lines[end + 1 :])
        and bool(SAFE_LABEL.fullmatch(record["name"]))
    )


def package_content(bundle, record, index, repository):
    members = bundle.get("members")
    validate(isinstance(members, list) and 0 < len(members) <= 128, "Package needs exact members")
    present = {
        (row["id"], row["record"]["version"]): row for row in index if row["kind"] == "skill"
    }
    seen = set()
    all_low = True
    for member in members:
        validate(
            isinstance(member, dict) and set(member) <= {"library_id", "id", "version", "purpose"},
            "Invalid package member",
        )
        skill, version = member.get("id"), member.get("version")
        validate(
            isinstance(skill, str)
            and SKILL_ID.fullmatch(skill)
            and isinstance(version, str)
            and VERSION.fullmatch(version)
            and member.get("library_id") == f"github:{repository.lower()}"
            and (skill, version) in present
            and skill not in seen,
            "Package member is missing, duplicated or outside this reviewed repository",
        )
        seen.add(skill)
        all_low = (
            all_low
            and member.get("purpose") is None
            and present[(skill, version)]["status"] == "low"
        )
    return (
        all_low
        and bool(SAFE_LABEL.fullmatch(record["name"]))
        and (not record["description"] or record["description"] in SAFE_DESCRIPTIONS)
    )


def classify(raw, index, repository):
    validate(len(raw) <= 24 * 1024 * 1024, "Snapshot exceeds the review size limit")
    bundle = json.loads(raw)
    validate(
        isinstance(bundle, dict) and type(bundle.get("format")) is int and bundle["format"] == 1,
        "Unknown submission format",
    )
    kind, record, lineage = bundle.get("kind"), bundle.get("record"), bundle.get("lineage")
    validate(
        kind in ("skill", "package")
        and isinstance(record, dict)
        and isinstance(lineage, str)
        and REVISION.fullmatch(lineage),
        "Invalid submission identity",
    )
    validate(
        isinstance(record.get("version"), str) and VERSION.fullmatch(record["version"]),
        "Invalid semantic version",
    )
    validate(
        isinstance(record.get("name"), str)
        and 0 < len(record["name"].strip()) <= 120
        and isinstance(record.get("description"), str)
        and len(record["description"]) <= 4096,
        "Invalid name or description",
    )
    required = {"name", "description", "version", "parent", "change_note"}
    if kind == "skill":
        allowed = required | {"slug", "categories", "tags"}
        for field in ("categories", "tags"):
            labels = record.get(field, [])
            validate(
                isinstance(labels, list)
                and len(labels) <= 64
                and all(isinstance(item, str) and 0 < len(item) <= 120 for item in labels),
                "Invalid labels",
            )
    else:
        allowed = required
    validate(set(record) <= allowed, "Unknown metadata field")
    for field in ("parent", "change_note"):
        value = record.get(field)
        validate(
            value is None or isinstance(value, str) and 0 < len(value) <= 4096,
            "Invalid revision metadata",
        )
    if kind == "skill":
        validate(
            set(bundle) == {"format", "kind", "lineage", "record", "manifest", "files"},
            "Unknown Skill fields",
        )
        low = skill_content(bundle, record)
    else:
        validate(
            set(bundle) == {"format", "kind", "lineage", "record", "members"},
            "Unknown package fields",
        )
        low = package_content(bundle, record, index, repository)
    return bundle, "low" if low else "review"


def path_for(root, collection, filename):
    path = root / ".skilldb" / collection / filename
    for item in (path, path.parent, path.parent.parent):
        validate(not item.is_symlink(), "Repository data must not contain symbolic links")
    return path


def read_json(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    validate(not temporary.is_symlink(), "Unsafe temporary path")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def load_index(root):
    path = root / ".skilldb" / "index.json"
    validate(not path.is_symlink() and not path.parent.is_symlink(), "Unsafe index path")
    return read_json(path, {"format": 1, "entries": []}), path


def inspect(root, repository, selection=None):
    index, _ = load_index(root)
    if selection:
        submission, revision, decision = selection
        validate(
            IDENTIFIER.fullmatch(submission)
            and REVISION.fullmatch(revision)
            and decision in ("approve", "reject"),
            "Invalid manual approval",
        )
        inbox = [path_for(root, "inbox", submission + ".json")]
    else:
        folder = path_for(root, "inbox", "unused").parent
        inbox = sorted(folder.glob("*.json"))
    queue = []
    for path in inbox:
        submission = path.stem
        if not IDENTIFIER.fullmatch(submission):
            continue
        validate(not path.is_symlink() and path.is_file(), "Invalid inbox object")
        validate(path.stat().st_size <= 24 * 1024 * 1024, "Snapshot exceeds the review size limit")
        raw = path.read_bytes()
        revision = hashing(raw)
        prior = read_json(path_for(root, "reports", path.name), {})
        if selection:
            validate(
                selection[1] == revision
                and prior.get("revision") == revision
                and prior.get("state") == "needs_review",
                "Approval applies only to the pending revision",
            )
        elif prior.get("revision") == revision:
            continue
        try:
            _, risk = classify(raw, index["entries"], repository)
            decision = selection[2] if selection else None
            state = (
                "rejected"
                if decision == "reject"
                else ("accepted" if decision == "approve" or risk == "low" else "needs_review")
            )
            reason = None
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            state, risk, reason = "failed", None, str(error)[:240] or "Invalid snapshot"
        queue.append(
            {
                "submission": submission,
                "revision": revision,
                "state": state,
                "status": risk,
                "reason": reason,
            }
        )
        if len(queue) >= 96:
            break
    return queue


def formal_id(index, bundle):
    kind, lineage = bundle["kind"], bundle["lineage"]
    known = next(
        (row["id"] for row in index if row.get("kind") == kind and row.get("lineage") == lineage),
        None,
    )
    if known:
        return known
    occupied = {row["id"] for row in index}
    prefix = "USR" if kind == "skill" else "PKG"
    number = int(lineage[:14], 16) % 900000000000 + 100000000000
    for _ in range(len(occupied) + 1):
        value = f"{prefix}-{number:012d}"
        if value not in occupied:
            return value
        number = 100000000000 if number >= 999999999999 else number + 1
    raise ValueError("No available local catalog identifier")


def publish(root, repository, verdicts, selection=None):
    index, index_path = load_index(root)
    observed = {row["submission"]: row for row in inspect(root, repository, selection)}
    reports = []
    for verdict in verdicts:
        submission = verdict["submission"]
        validate(
            IDENTIFIER.fullmatch(submission) and REVISION.fullmatch(verdict["revision"]),
            "Invalid verdict",
        )
        if observed.get(submission) != verdict:
            continue
        raw = path_for(root, "inbox", submission + ".json").read_bytes()
        if hashing(raw) != verdict["revision"]:
            continue
        state = verdict["state"]
        messages = {
            "accepted": "审核通过，已收录固定版本。",
            "needs_review": "自动检验完成。内容权限或风险需由仓库所有者判断。",
            "failed": "文件格式、锁定成员或完整性检验失败。",
            "rejected": "仓库所有者已拒绝此快照。",
        }
        report = {
            "state": state,
            "revision": verdict["revision"],
            "message": messages[state],
            "reasons": [verdict["reason"]] if verdict["reason"] else [],
        }
        if state == "accepted":
            bundle, risk = classify(raw, index["entries"], repository)
            identifier = formal_id(index["entries"], bundle)
            candidate = {
                "id": identifier,
                "kind": bundle["kind"],
                "lineage": bundle["lineage"],
                "revision": verdict["revision"],
                "status": risk,
                "submission_id": submission,
                "record": bundle["record"],
            }
            payload_field = "manifest" if bundle["kind"] == "skill" else "members"
            candidate[payload_field] = bundle[payload_field]
            same = next(
                (
                    entry
                    for entry in index["entries"]
                    if entry["id"] == identifier
                    and entry["record"]["version"] == bundle["record"]["version"]
                ),
                None,
            )
            if same and same[payload_field] != candidate[payload_field]:
                report.update(
                    state="failed",
                    message="已收录的版本内容不同，请保存新版本。",
                    reasons=["Existing version is immutable"],
                )
            else:
                if same is None:
                    index["entries"].append(candidate)
                report["official_id"] = identifier
        reports.append((path_for(root, "reports", submission + ".json"), report))
    if any(report["state"] == "accepted" for _, report in reports):
        write_json(index_path, index)
    for path, report in reports:
        write_json(path, report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("check", "publish"))
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    root = Path.cwd()
    selection = None
    if os.environ.get("REVIEW_ID"):
        validate(
            os.environ["GITHUB_ACTOR"].casefold() == repository.split("/")[0].casefold(),
            "Only the repository owner can approve a revision",
        )
        selection = (
            os.environ["REVIEW_ID"],
            os.environ["REVIEW_REVISION"],
            os.environ["REVIEW_DECISION"],
        )
    if args.stage == "check":
        verdicts = inspect(root, repository, selection)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(
                "verdicts=" + json.dumps(verdicts, ensure_ascii=True, separators=(",", ":")) + "\n"
            )
    else:
        publish(root, repository, json.loads(os.environ["VERDICTS"]), selection)


if __name__ == "__main__":
    main()
