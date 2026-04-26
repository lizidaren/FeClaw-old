"""
记忆服务 (MemoryService)
提供 OpenClaw 工作区的每日记忆和长期记忆管理功能。

记忆格式规范（遵循 public/feclaw/index.md）：
  - 每日笔记: memory/YYYY-MM-DD.md —— 发生了什么事的原始日志
  - 长期记忆: MEMORY.md —— 整理过的记忆，浓缩的精华

每日文件格式：
  ## YYYY-MM-DD 日志
  ### Slot[N] [HH:MM] - X. 改进点名称
  **检查目标:** ...
  **运行结果:** ...
  **结论:** ...

长期记忆文件格式：
  ## 📇 索引（快速导航）
  ## 主题名称
  ### 子主题
"""

import os
import re
import glob
from datetime import datetime, date
from typing import List, Optional, Dict, Any


# OpenClaw 工作区路径
OPENCLAW_WORKSPACE = os.path.expanduser("~/.openclaw/workspace")
MEMORY_DIR = os.path.join(OPENCLAW_WORKSPACE, "memory")
MEMORY_FILE = os.path.join(OPENCLAW_WORKSPACE, "MEMORY.md")


class MemoryService:
    """记忆服务：管理每日记忆和长期记忆的读写"""

    def __init__(self, user_id: str = "openclaw"):
        """
        初始化记忆服务。

        Args:
            user_id: 用户标识（当前固定为 openclaw）
        """
        self.user_id = user_id
        self.memory_dir = MEMORY_DIR
        self.memory_file = MEMORY_FILE
        self._ensure_memory_dir()

    # ----------------------------------------------------------
    # 路径工具
    # ----------------------------------------------------------

    def _ensure_memory_dir(self) -> None:
        """确保 memory 目录存在"""
        os.makedirs(self.memory_dir, exist_ok=True)

    def _daily_path(self, dt: Optional[date] = None) -> str:
        """获取指定日期的每日记忆文件路径"""
        if dt is None:
            dt = datetime.now().date()
        filename = f"{dt.isoformat()}.md"
        return os.path.join(self.memory_dir, filename)

    # ----------------------------------------------------------
    # 每日记忆操作
    # ----------------------------------------------------------

    def append_slot(
        self,
        slot_number: int,
        title: str,
        content: str,
        dt: Optional[date] = None,
    ) -> str:
        """
        向指定日期的每日记忆追加一个 Slot 记录。

        Args:
            slot_number: Slot 编号（如 1, 2, 3...）
            title: Slot 标题（如 "代码检查: VFS 图片去重"）
            content: Slot 正文内容
            dt: 日期（默认为今天）

        Returns:
            被写入的文件路径
        """
        filepath = self._daily_path(dt)

        # 如果文件不存在，先写标题行
        if not os.path.exists(filepath):
            header = f"## {dt.isoformat()} 日志\n\n"
        else:
            header = ""

        # Slot 行
        time_str = datetime.now().strftime("%H:%M")
        slot_line = f"### Slot{slot_number} [{time_str}] - {slot_number}. {title}\n\n"

        # 内容
        body_lines = content.strip().split("\n")
        body = "\n".join(f"  {line}" if line.strip() else "" for line in body_lines)
        body = slot_line + body + "\n\n"

        with open(filepath, "a", encoding="utf-8") as f:
            if header:
                f.write(header)
            f.write(body)

        return filepath

    def append_section(
        self,
        section_title: str,
        content: str,
        level: int = 2,
        dt: Optional[date] = None,
    ) -> str:
        """
        向指定日期的每日记忆追加一个自由小节。

        Args:
            section_title: 小节标题
            content: 小节内容
            level: 标题级别（2=##, 3=###）
            dt: 日期

        Returns:
            被写入的文件路径
        """
        filepath = self._daily_path(dt)
        prefix = "#" * level

        if not os.path.exists(filepath):
            header = f"## {dt.isoformat()} 日志\n\n"
        else:
            header = ""

        body = f"{prefix} {section_title}\n\n{content.strip()}\n\n"

        with open(filepath, "a", encoding="utf-8") as f:
            if header:
                f.write(header)
            f.write(body)

        return filepath

    def read_daily(self, dt: Optional[date] = None) -> str:
        """
        读取指定日期的每日记忆。

        Args:
            dt: 日期（默认为今天）

        Returns:
            文件内容，如果不存在则返回空字符串
        """
        filepath = self._daily_path(dt)
        if not os.path.exists(filepath):
            return ""
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read()

    def list_daily_files(self) -> List[Dict[str, Any]]:
        """
        列出所有每日记忆文件。

        Returns:
            文件信息列表，按日期升序排列
        """
        self._ensure_memory_dir()
        pattern = os.path.join(self.memory_dir, "*.md")
        files = []
        for f in glob.glob(pattern):
            basename = os.path.basename(f)
            # 跳过非日期文件（如 expected-recognition-output.md）
            if not re.match(r"\d{4}-\d{2}-\d{2}\.md$", basename):
                continue
            stat = os.stat(f)
            files.append({
                "name": basename,
                "path": f,
                "date": basename.replace(".md", ""),
                "size": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })
        return sorted(files, key=lambda x: x["name"])

    # ----------------------------------------------------------
    # 长期记忆操作
    # ----------------------------------------------------------

    def read_long_term(self) -> str:
        """
        读取长期记忆文件（MEMORY.md）。

        Returns:
            文件内容，如果不存在则返回空字符串
        """
        if not os.path.exists(self.memory_file):
            return ""
        with open(self.memory_file, "r", encoding="utf-8") as f:
            return f.read()

    def append_long_term(self, section_title: str, content: str) -> str:
        """
        向长期记忆追加一个新章节。

        Args:
            section_title: 章节标题
            content: 章节内容

        Returns:
            被写入的文件路径
        """
        if not os.path.exists(self.memory_file):
            header = "# MEMORY.md - 长期记忆\n\n> 记忆是有限的，如果想记住某事，就把它写入文件。\n\n---\n\n"
        else:
            header = ""

        body = f"## {section_title}\n\n{content.strip()}\n\n"

        with open(self.memory_file, "a", encoding="utf-8") as f:
            if header:
                f.write(header)
            f.write(body)

        return self.memory_file

    # ----------------------------------------------------------
    # 格式验证
    # ----------------------------------------------------------

    def validate_daily_format(self, content: str) -> Dict[str, Any]:
        """
        验证每日记忆内容是否符合格式规范。

        Args:
            content: 记忆内容

        Returns:
            验证结果字典，包含 valid 和 issues 列表
        """
        issues = []
        lines = content.split("\n")

        # 检查是否有日期标题
        has_date_header = any(
            re.match(r"^## \d{4}-\d{2}-\d{2} 日志$", line.strip())
            for line in lines
        )
        if not has_date_header:
            issues.append("缺少日期标题 '## YYYY-MM-DD 日志'")

        # 检查 Slot 格式
        slot_pattern = re.compile(r"^### Slot(\d+) \[(\d{2}:\d{2})\] - \d+\. .+$")
        slot_count = 0
        for line in lines:
            m = slot_pattern.match(line.strip())
            if m:
                slot_count += 1
                # 检查时间格式合理性（00:00 - 23:59）
                time_str = m.group(2)
                h, m_ = map(int, time_str.split(":"))
                if h > 23 or m_ > 59:
                    issues.append(f"Slot 时间不合理: {time_str}")

        if slot_count == 0:
            issues.append("无 Slot 记录")

        return {
            "valid": len(issues) == 0,
            "slot_count": slot_count,
            "issues": issues,
        }

    # ----------------------------------------------------------
    # 记忆提炼（每日 → 长期）
    # ----------------------------------------------------------

    def promote_to_long_term(
        self,
        days: int = 3,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        从最近 N 天的每日记忆中提炼重要内容，追加到 MEMORY.md。

        提炼逻辑：
        - 提取包含 '**结论:**' 的 Slot 条目
        - 提取包含 '✅' 或 '❌' 的问题记录
        - 自动去重（MEMORY.md 中已存在的内容不重复追加）

        Args:
            days: 回溯天数（默认 3 天）
            dry_run: True 则只返回提议内容，不实际写入

        Returns:
            dict: {
                "promoted": [promoted_items],
                "skipped": [skipped_reasons],
                "written": bool,
            }
        """
        import re
        from datetime import timedelta

        # 读取最近 N 天的每日文件
        today = datetime.now().date()
        daily_files = []
        for i in range(1, days + 1):
            dt = today - timedelta(days=i)
            content = self.read_daily(dt)
            if content.strip():
                daily_files.append({"date": dt, "content": content})

        if not daily_files:
            return {"promoted": [], "skipped": ["无每日记忆文件"], "written": False}

        # 读取现有 MEMORY.md 用于去重
        existing = self.read_long_term()

        # Slot 条目提取正则
        slot_pattern = re.compile(
            r"^### Slot(\d+) \[(\d{2}:\d{2})\] - \d+\. (.+?)\n\n"
            r"(.*?)(?=\n### |\n## |\Z)",
            re.MULTILINE | re.DOTALL,
        )
        conclusion_pattern = re.compile(r"\*\*结论[:：]\*\* (.+)")
        status_pattern = re.compile(r"(✅|❌)")

        promoted = []
        skipped = []
        new_entries = []

        for df in daily_files:
            for m in slot_pattern.finditer(df["content"]):
                slot_num = m.group(1)
                time_str = m.group(2)
                slot_title = m.group(3).strip()
                body = m.group(4).strip()

                # 查找结论
                conclusion_match = conclusion_pattern.search(body)
                has_conclusion = conclusion_match is not None

                # 查找状态标记
                status_matches = status_pattern.findall(body)
                has_status = bool(status_matches)

                # 查找"问题记录"小节中的 ✅/❌ 条目
                issue_pattern = re.compile(r"^\| (.+?) \| (.+?) \|.*?\|.*?(✅|❌)", re.MULTILINE)
                issue_items = issue_pattern.findall(body)

                if has_conclusion or has_status or issue_items:
                    # 生成摘要文本
                    lines = body.split("\n")
                    # 取前 5 行作为摘要（去掉太长的大段内容）
                    summary_lines = [l for l in lines if l.strip() and not l.strip().startswith("**")]
                    summary = "\n".join(summary_lines[:5])
                    if len(summary) > 300:
                        summary = summary[:300] + "..."

                    entry = {
                        "date": df["date"].isoformat(),
                        "slot": slot_num,
                        "title": slot_title,
                        "conclusion": conclusion_match.group(1) if conclusion_match else None,
                        "summary": summary,
                        "status": status_matches[0] if status_matches else None,
                    }

                    # 去重检查：标题 + 日期 均存在于 MEMORY.md 则跳过
                    if slot_title in existing and df["date"].isoformat() in existing:
                        skipped.append(f"{df['date'].isoformat()} {slot_title}")
                        continue

                    promoted.append(entry)
                    if not dry_run:
                        new_entries.append(entry)

        # 写入 MEMORY.md
        written = False
        if new_entries and not dry_run:
            today_str = datetime.now().date().isoformat()
            section = f"## 改进记录（{today_str}）\n\n"
            section += "| 日期 | Slot | 标题 | 结论 |\n"
            section += "|------|------|------|------|\n"
            for e in new_entries:
                conclusion = e["conclusion"] or e["summary"][:50] + "..." if e["summary"] else "—"
                section += f"| {e['date']} | Slot{e['slot']} | {e['title']} | {conclusion} |\n"
            section += "\n"

            self.append_long_term(f"改进记录（{today_str}）", section)
            written = True

        return {
            "promoted": promoted,
            "skipped": skipped,
            "written": written,
            "dry_run": dry_run,
        }

    # ----------------------------------------------------------
    # 每日记忆维护（清理/归档）
    # ----------------------------------------------------------

    def cleanup_old_daily(self, keep_days: int = 30) -> Dict[str, Any]:
        """
        清理过旧的每日记忆文件（移到 archive/ 或删除）。

        Args:
            keep_days: 保留最近 N 天的文件（默认 30 天）

        Returns:
            dict: {"deleted": [filenames], "kept": count}
        """
        from datetime import timedelta

        cutoff = datetime.now().date() - timedelta(days=keep_days)
        all_files = self.list_daily_files()
        deleted = []

        for f in all_files:
            file_date = datetime.strptime(f["date"], "%Y-%m-%d").date()
            if file_date < cutoff:
                # 过旧文件：移到 archive/ 或直接删除
                archive_dir = os.path.join(self.memory_dir, "archive")
                os.makedirs(archive_dir, exist_ok=True)
                dest = os.path.join(archive_dir, f["name"])
                os.rename(f["path"], dest)
                deleted.append(f["name"])

        return {
            "deleted": deleted,
            "kept": len(all_files) - len(deleted),
        }
