"""Repository checks before the repo goes public: no secrets, neutral wording."""
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SECRET_PATTERNS = [
    re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[=:]\s*['\"][^'\"\s$]{8,}['\"]"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),  # CDS-style UUID key
    re.compile(r"ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"),
]
TEXT_EXT = {".py", ".js", ".json", ".yml", ".yaml", ".md", ".html", ".css", ".txt", ".toml", ".cfg", ".sh"}


def _tracked():
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout.split()
    return [REPO / p for p in out if (REPO / p).is_file()]


def test_no_env_or_credential_files():
    bad = [p for p in _tracked() if p.name in (".env", ".sftp.env", ".cdsapirc") or p.suffix in (".pem", ".key")]
    assert not bad, bad


def test_no_secret_like_strings():
    hits = []
    for p in _tracked():
        if p.suffix not in TEXT_EXT or p.stat().st_size > 3_000_000 or "tests" in p.parts:
            continue
        txt = p.read_text(errors="ignore")
        for pat in SECRET_PATTERNS:
            if pat.search(txt):
                hits.append((str(p.relative_to(REPO)), pat.pattern[:30]))
    assert not hits, hits


def test_neutral_vessel_wording_in_v2_and_viewer():
    roots = [REPO / "src" / "maritime_monitor" / "v2", REPO / "viewer" / "js", REPO / "config" / "v2"]
    bad = []
    for root in roots:
        for p in root.rglob("*"):
            if p.is_file() and p.suffix in TEXT_EXT:
                for m in re.finditer(r"(?i)dark[_ ]?(vessel|ship|target|fleet)", p.read_text(errors="ignore")):
                    bad.append((str(p.relative_to(REPO)), m.group(0)))
    assert not bad, bad
