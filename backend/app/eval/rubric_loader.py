"""Versioned Markdown+YAML rubric loading and prompt compilation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.core.config import ROOT_DIR

RUBRIC_DIR = ROOT_DIR / "eval" / "rubrics"
REQUIRED_FRONTMATTER = {"id", "version", "domain", "title", "updated_at", "changelog"}


@dataclass(frozen=True)
class Rubric:
    id: str
    version: str
    domain: str
    title: str
    updated_at: str
    changelog: list[str]
    content: str
    sha256: str
    path: Path

    def api_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "domain": self.domain,
            "title": self.title,
            "sha256": self.sha256,
            "changelog": self.changelog,
            "content": self.content,
        }


def _parse_frontmatter(raw: str, path: Path) -> tuple[dict[str, Any], str]:
    normalized = raw.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError(f"Rubric {path.name} is missing YAML frontmatter")
    marker = normalized.find("\n---\n", 4)
    if marker < 0:
        raise ValueError(f"Rubric {path.name} has unterminated YAML frontmatter")
    metadata = yaml.safe_load(normalized[4:marker])
    if not isinstance(metadata, dict):
        raise ValueError(f"Rubric {path.name} frontmatter must be an object")
    missing = REQUIRED_FRONTMATTER - set(metadata)
    if missing:
        raise ValueError(f"Rubric {path.name} missing frontmatter keys: {sorted(missing)}")
    body = normalized[marker + 5 :].strip()
    if not body:
        raise ValueError(f"Rubric {path.name} has no Markdown body")
    return metadata, body


def load_rubric(path: Path) -> Rubric:
    raw_bytes = path.read_bytes()
    raw = raw_bytes.decode("utf-8")
    metadata, body = _parse_frontmatter(raw, path)
    canonical_bytes = raw.replace("\r\n", "\n").encode("utf-8")
    changelog = metadata["changelog"]
    if isinstance(changelog, str):
        changelog = [changelog]
    if not isinstance(changelog, list) or not all(isinstance(item, str) for item in changelog):
        raise ValueError(f"Rubric {path.name} changelog must be a list of strings")
    rubric = Rubric(
        id=str(metadata["id"]),
        version=str(metadata["version"]),
        domain=str(metadata["domain"]),
        title=str(metadata["title"]),
        updated_at=str(metadata["updated_at"]),
        changelog=changelog,
        content=body,
        sha256=hashlib.sha256(canonical_bytes).hexdigest(),
        path=path,
    )
    expected_name = f"{rubric.id}_{rubric.version}.md"
    if path.name != expected_name:
        raise ValueError(f"Rubric filename {path.name} must be {expected_name}")
    return rubric


def load_rubrics(directory: Path | None = None) -> list[Rubric]:
    root = directory or RUBRIC_DIR
    rubrics = [load_rubric(path) for path in sorted(root.glob("*_v*.md"))]
    if not rubrics:
        raise ValueError(f"No rubrics found in {root}")
    identities = {(rubric.id, rubric.version) for rubric in rubrics}
    if len(identities) != len(rubrics):
        raise ValueError("Duplicate rubric id/version")
    domains = [rubric.domain for rubric in rubrics]
    if "global" not in domains:
        raise ValueError("A global CNT+RED rubric is required")
    return rubrics


def rubric_fingerprint(rubrics: list[Rubric] | None = None) -> str:
    selected = rubrics or load_rubrics()
    manifest = "\n".join(f"{r.id}:{r.version}:{r.sha256}" for r in sorted(selected, key=lambda item: (item.id, item.version)))
    return hashlib.sha256(manifest.encode("utf-8")).hexdigest()


def compile_judge_prompt(domain: str, rubrics: list[Rubric] | None = None) -> str:
    available = rubrics or load_rubrics()
    selected = [rubric for rubric in available if rubric.domain in {"global", domain}]
    if not any(rubric.domain == "global" for rubric in selected):
        raise ValueError("Global rubric not found")
    sections = [f"## {rubric.title} ({rubric.id}:{rubric.version})\n\n{rubric.content}" for rubric in selected]
    return (
        "你是独立金融智能体评估员。仅依据当前轮投影评分，严格执行以下代码化评分规范。"
        "输出 JSON，必须先给 quoted_evidence，再给 layers、judge_reason 和 root_cause。\n\n"
        + "\n\n".join(sections)
    )


load_all_rubrics = load_rubrics
compute_rubric_sha256 = rubric_fingerprint
