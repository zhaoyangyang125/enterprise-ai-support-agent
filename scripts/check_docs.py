"""Check project Markdown links, the 16-week schedule, and committed secrets."""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


PLAN = Path("docs/16周开发计划.md")
COLLABORATION = Path("docs/collaboration.md")
INTERFACE = Path("docs/求职作品集界面设计与演示计划.md")
MARKDOWN_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
WEEK_ROW = re.compile(
    r"\*\*第\s*(\d+)\s*周\s*·\s*(\d{2})/(\d{2})[–-](\d{2})/(\d{2})\*\*"
)
SECRET_PATTERNS = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{30,})\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)
class CheckFailure(Exception):
    pass


def markdown_files(root: Path) -> list[Path]:
    return [
        path for path in source_files(root) if path.suffix.lower() == ".md"
    ]


def check_required_docs(root: Path) -> None:
    missing = [str(path) for path in (COLLABORATION, PLAN, INTERFACE) if not (root / path).is_file()]
    if missing:
        raise CheckFailure("缺少必要文档：" + ", ".join(missing))


def check_links(root: Path, files: list[Path]) -> None:
    errors: list[str] = []
    for file_path in files:
        content = file_path.read_text(encoding="utf-8")
        targets = []
        in_fence = False
        for line in content.splitlines():
            fence = re.match(r"^\s*(```+|~~~+)", line)
            if fence:
                in_fence = not in_fence
                continue
            if not in_fence:
                targets.extend(MARKDOWN_LINK.findall(line))
                reference = re.match(r"^ {0,3}\[(?!\^)[^\]]+\]:\s*(<[^>]+>|\S+)", line)
                if reference:
                    targets.append(reference.group(1))
        for target in targets:
            target = target.strip().strip("<>")
            parsed = urlsplit(target)
            if parsed.scheme or target.startswith("//") or not parsed.path:
                continue
            local_path = unquote(parsed.path)
            resolved = (file_path.parent / local_path).resolve()
            if not resolved.exists():
                errors.append(f"{file_path.relative_to(root)}: 链接目标不存在：{local_path}")
    if errors:
        raise CheckFailure("\n".join(errors))


def check_schedule(root: Path) -> None:
    plan_path = root / PLAN
    content = plan_path.read_text(encoding="utf-8")
    rows = [tuple(map(int, match.groups())) for match in WEEK_ROW.finditer(content)]
    if len(rows) != 16 or [row[0] for row in rows] != list(range(1, 17)):
        raise CheckFailure("开发计划必须按顺序恰好列出第 1 至第 16 周。")

    previous_start: dt.date | None = None
    first_start: dt.date | None = None
    last_end: dt.date | None = None
    start_year = 2026
    last_month = rows[0][1]
    for number, start_month, start_day, end_month, end_day in rows:
        if start_month < last_month:
            start_year += 1
        start = dt.date(start_year, start_month, start_day)
        end_year = start_year + (1 if end_month < start_month else 0)
        end = dt.date(end_year, end_month, end_day)
        if start.weekday() != 0 or end.weekday() != 6 or (end - start).days != 6:
            raise CheckFailure(f"第 {number} 周必须是连续的周一至周日七天。")
        if previous_start is not None and start != previous_start + dt.timedelta(days=7):
            raise CheckFailure(f"第 {number} 周与前一周之间存在日期断档或重叠。")
        first_start = first_start or start
        previous_start = start
        last_end = end
        last_month = start_month

    if first_start != dt.date(2026, 12, 14) or last_end != dt.date(2027, 4, 4):
        raise CheckFailure("16 周计划日期应从 2026-12-14 连续至 2027-04-04。")

    interface_text = (root / INTERFACE).read_text(encoding="utf-8")
    expected_link = "16周开发计划.md"
    if not re.search(r"\]\([^)]*" + re.escape(expected_link) + r"(?:#[^)]*)?\)", interface_text):
        raise CheckFailure("界面设计文档必须包含指向唯一周表 16 周开发计划的本地链接。")


def source_files(root: Path) -> list[Path]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            check=True,
            capture_output=True,
        )
        candidates = [root / entry.decode("utf-8") for entry in result.stdout.split(b"\0") if entry]
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        raise CheckFailure("需要 git 来枚举已跟踪及未忽略文件进行密钥扫描。") from error
    return sorted(path for path in candidates if path.is_file())


def check_secrets(root: Path) -> None:
    findings: list[str] = []
    for path in source_files(root):
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line_number, line in enumerate(content.splitlines(), 1):
            if any(pattern.search(line) for pattern in SECRET_PATTERNS):
                findings.append(f"{path.relative_to(root)}:{line_number}")
    if findings:
        raise CheckFailure("疑似凭证或私钥，请移除并轮换相关凭证：\n" + "\n".join(findings))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    root = parser.parse_args().root.resolve()
    try:
        check_required_docs(root)
        check_links(root, markdown_files(root))
        check_schedule(root)
        check_secrets(root)
    except CheckFailure as error:
        print(f"文档/密钥检查失败：{error}", file=sys.stderr)
        return 1
    print("文档链接、16 周日期和密钥扫描均通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
