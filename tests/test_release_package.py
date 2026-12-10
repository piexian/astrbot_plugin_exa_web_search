import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/package_release.py"
PLUGIN = "astrbot_plugin_exa_web_search"
NOTES = "## v2.0.1 - 2026-11-2\n\n- 本版说明\n"
NEIGHBOR = "## v2.0.10 - 2026-11-3\n\n- 其他版本的说明\n"


class ReleasePackageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "source"
        self.output = Path(temp.name) / "package"
        subprocess.run(["git", "clone", "-q", ROOT, self.repo], check=True)
        self.changelog = self.repo / "CHANGELOG.md"

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def snapshot(self, tag, author="one"):
        (self.repo / "metadata.yaml").write_text(
            f"version: {tag}\nauthor: {author}\n", encoding="utf-8"
        )
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        )
        return self.git("rev-parse", "HEAD")

    def package(self, *args, check=True):
        return subprocess.run(
            [sys.executable, SCRIPT, "HEAD", self.output, *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=check,
        )

    def test_whole_push_version_and_exact_notes(self):
        old = "## v2.0.0 - 2026-11-1\n\n- 上一版\n"
        self.changelog.write_text(f"{NEIGHBOR}\n{NOTES}\n{old}", encoding="utf-8")
        before = self.snapshot("v2.0.0")
        self.snapshot("v2.0.0", author="two")
        self.assertIn(
            "version_changed=false",
            self.package("--before", before).stdout.splitlines(),
        )

        self.snapshot("v2.0.1")
        self.snapshot("v2.0.1", author="two")
        self.assertEqual(
            self.package("--before", before).stdout.splitlines(),
            ["tag=v2.0.1", "version_changed=true"],
        )
        self.assertEqual(
            (self.output / "release-notes.md").read_text(encoding="utf-8"),
            NOTES,
        )

    def test_missing_or_empty_section_stops_packaging(self):
        for log in (NEIGHBOR, "## v2.0.1 - 2026-11-2\n \t\n" + NEIGHBOR):
            with self.subTest(log=log):
                self.changelog.write_text(log, encoding="utf-8")
                self.snapshot("v2.0.1")
                result = self.package(check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CHANGELOG.md 缺少 v2.0.1", result.stderr)
                self.assertFalse(self.output.exists())

    def test_archive_contains_complete_tracked_install_tree(self):
        self.changelog.write_text(NOTES, encoding="utf-8")
        for name in (
            "tools/template.txt",
            "contract/example/schema.json",
            "skills/code-search/references/query.md",
        ):
            resource = self.repo / name
            resource.parent.mkdir(parents=True, exist_ok=True)
            resource.write_bytes(b"committed")
        self.snapshot("v2.0.1")
        (self.repo / "tools/template.txt").write_bytes(b"working copy")
        (self.repo / "tools/local.sqlite3").touch()
        self.package()

        expected = {
            "README.md",
            "CHANGELOG.md",
            "LICENSE",
            "logo.png",
            "main.py",
            "metadata.yaml",
            "_conf_schema.json",
            "service_protocol.py",
            "docs/plugin-api.md",
            *self.git("ls-files", "--", "tools", "contract", "skills").splitlines(),
        }
        with ZipFile(self.output / f"{PLUGIN}-v2.0.1.zip") as archive:
            self.assertEqual(
                {info.filename for info in archive.infolist() if not info.is_dir()},
                {f"{PLUGIN}/{path}" for path in expected},
            )
            self.assertEqual(archive.read(f"{PLUGIN}/tools/template.txt"), b"committed")
