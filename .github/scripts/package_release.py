"""从指定 Git 提交生成 AstrBot 插件 ZIP 和同版本的发布说明。"""

import argparse
import re
import subprocess
from pathlib import Path

PLUGIN = "astrbot_plugin_exa_web_search"
PACKAGE_PATHS = (
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "logo.png",
    "main.py",
    "metadata.yaml",
    "_conf_schema.json",
    "service_protocol.py",
    "tools/",
    "contract/",
    "skills/",
    "docs/plugin-api.md",
)


def git_file(commit: str, path: str) -> str:
    return subprocess.check_output(
        ["git", "show", f"{commit}:{path}"], encoding="utf-8"
    )


def version_at(commit: str) -> str:
    match = re.search(
        r"""^version:[ \t]+(["']?)(v[0-9]+\.[0-9]+\.[0-9]+)\1(?:[ \t]+#.*)?[ \t]*$""",
        git_file(commit, "metadata.yaml"),
        re.MULTILINE,
    )
    if not match:
        raise SystemExit(f"{commit}: metadata.yaml 的 version 必须是 vX.Y.Z")
    return match[2]


def release_notes(commit: str, tag: str) -> str:
    sections = re.split(r"(?m)(?=^##[ \t]+)", git_file(commit, "CHANGELOG.md"))
    date = r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
    for section in sections:
        heading, _, body = section.partition("\n")
        if re.fullmatch(rf"## {re.escape(tag)} - {date}[ \t]*", heading):
            if body.strip():
                return section.rstrip("\n") + "\n"
            break
    raise SystemExit(f"{commit}: CHANGELOG.md 缺少 {tag} 小节或正文为空")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    parser.add_argument("output", type=Path)
    parser.add_argument("--before", default="", help="本次 push 之前的提交")
    args = parser.parse_args()

    tag = version_at(args.commit)
    changed = args.before not in ("", "0" * 40) and version_at(args.before) != tag
    notes = release_notes(args.commit, tag)
    args.output.mkdir(parents=True, exist_ok=True)
    archive = args.output / f"{PLUGIN}-{tag}.zip"
    subprocess.run(
        [
            "git",
            "archive",
            "--format=zip",
            f"--prefix={PLUGIN}/",
            f"--output={archive}",
            args.commit,
            "--",
            *PACKAGE_PATHS,
        ],
        check=True,
    )
    (args.output / "release-notes.md").write_text(notes, encoding="utf-8")
    print(f"tag={tag}")
    print(f"version_changed={str(changed).lower()}")


if __name__ == "__main__":
    main()
