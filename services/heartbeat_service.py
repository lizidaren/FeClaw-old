"""
心跳服务
定期执行维护任务
"""

import os
import yaml
import logging
import threading
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

from models.database import SessionLocal

logger = logging.getLogger(__name__)


# ============================================================================
# HeartbeatService 类 - 封装心跳服务逻辑
# ============================================================================

class HeartbeatService:
    """
    心跳服务类
    
    提供统一的心跳任务执行、健康检查、统计记录功能。
    支持任务超时控制，避免单个任务阻塞整个心跳流程。
    """
    
    # 默认任务超时（秒）
    DEFAULT_TASK_TIMEOUT = 30
    
    def __init__(self, task_timeout: int = DEFAULT_TASK_TIMEOUT):
        """
        初始化心跳服务
        
        Args:
            task_timeout: 单个任务的最大执行时间（秒）
        """
        self.task_timeout = task_timeout
        self._last_run_stats: Optional[Dict[str, Any]] = None
    
    # ------------------------------------------------------------------------
    # 静态工具方法
    # ------------------------------------------------------------------------
    
    @staticmethod
    def get_heartbeat_config_path() -> str:
        """
        获取心跳配置文件路径
        
        Returns:
            heartbeat.md 文件的绝对路径
        """
        # OpenClaw workspace 路径
        workspace = os.path.expanduser("~/.openclaw/workspace")
        return os.path.join(workspace, "heartbeat.md")
    
    @staticmethod
    def load_heartbeat_config() -> Dict[str, Any]:
        """
        读取心跳配置

        Returns:
            配置字典
        """
        config_path = get_heartbeat_config_path()

        if not os.path.exists(config_path):
            return {
                "enabled": False,
                "interval": 2,
                "tasks": []
            }

        try:
            with open(config_path, "r", encoding="utf-8") as f:
                content = f.read()

            # 解析简单的 YAML 格式
            config = {
                "enabled": True,
                "interval": 2,
                "tasks": []
            }

            for line in content.split("\n"):
                line = line.strip()
                if line.startswith("interval:"):
                    try:
                        config["interval"] = int(line.split(":", 1)[1].strip())
                    except (ValueError, IndexError):
                        pass
                elif line.startswith("enabled:"):
                    config["enabled"] = line.split(":", 1)[1].strip().lower() == "true"
                elif line.startswith("- name:"):
                    task_name = line.split(":", 1)[1].strip()
                    task = {"name": task_name, "description": ""}
                    config["tasks"].append(task)
                elif line.startswith("description:") and config["tasks"]:
                    config["tasks"][-1]["description"] = line.split(":", 1)[1].strip()

            return config
        except Exception as e:
            logger.error(f"[Heartbeat] Error loading config: {e}")
            return {
                "enabled": False,
                "interval": 2,
                "tasks": []
            }
    
    @staticmethod
    def get_next_heartbeat_time() -> Optional[datetime]:
        """获取下次心跳执行时间"""
        config = HeartbeatService.load_heartbeat_config()
        if not config.get("enabled", False):
            return None

        interval_hours = config.get("interval", 2)
        return datetime.now() + timedelta(hours=interval_hours)
    
    # ------------------------------------------------------------------------
    # 核心执行方法
    # ------------------------------------------------------------------------
    
    def execute_heartbeat_tasks(self) -> Dict[str, Any]:
        """
        执行心跳任务列表（带超时控制）

        Returns:
            执行结果
        """
        config = self.load_heartbeat_config()

        if not config.get("enabled", False):
            return {"status": "disabled", "executed": 0}

        start_time = datetime.now()
        logger.info(f"[Heartbeat] Starting heartbeat tasks at {start_time.isoformat()}")

        results = {
            "executed": 0,
            "succeeded": 0,
            "failed": 0,
            "timed_out": 0,
            "tasks": [],
            "duration_ms": 0
        }

        for task in config.get("tasks", []):
            task_name = task.get("name", "unknown")
            task_desc = task.get("description", "")

            logger.info(f"[Heartbeat] Executing task: {task_name} - {task_desc}")

            task_result = self._execute_single_task_with_timeout(task_name)
            results["executed"] += 1
            
            if task_result["status"] == "success":
                results["succeeded"] += 1
            elif task_result["status"] == "timeout":
                results["timed_out"] += 1
                results["failed"] += 1
            else:
                results["failed"] += 1
            
            results["tasks"].append({
                "name": task_name,
                "status": task_result["status"],
                "duration_ms": task_result.get("duration_ms", 0),
                "error": task_result.get("error")
            })

        end_time = datetime.now()
        results["duration_ms"] = int((end_time - start_time).total_seconds() * 1000)
        
        logger.info(f"[Heartbeat] Completed: executed={results['executed']}, "
              f"succeeded={results['succeeded']}, failed={results['failed']}, "
              f"timed_out={results['timed_out']}, duration={results['duration_ms']}ms")
        
        self._last_run_stats = results
        return results
    
    def _execute_single_task_with_timeout(self, task_name: str) -> Dict[str, Any]:
        """
        带超时控制的单个任务执行

        Args:
            task_name: 任务名称

        Returns:
            执行结果字典
        """
        start_time = datetime.now()
        task_result: bool = False
        task_exception: Optional[str] = None
        
        def run_task():
            nonlocal task_result, task_exception
            try:
                task_result = self._execute_single_task(task_name)
            except Exception as e:
                task_exception = str(e)
        
        thread = threading.Thread(target=run_task)
        thread.daemon = True
        thread.start()
        thread.join(timeout=self.task_timeout)
        
        end_time = datetime.now()
        duration_ms = int((end_time - start_time).total_seconds() * 1000)
        
        if thread.is_alive():
            # 任务超时
            logger.warning(f"[Heartbeat] Task {task_name} timed out after {self.task_timeout}s")
            return {
                "status": "timeout",
                "duration_ms": duration_ms,
                "error": f"Task exceeded timeout of {self.task_timeout}s"
            }
        
        if task_exception:
            return {
                "status": "error",
                "duration_ms": duration_ms,
                "error": task_exception
            }
        
        # 任务完成
        return {
            "status": "success" if task_result else "failed",
            "duration_ms": duration_ms
        }
    
    def _execute_single_task(self, task_name: str) -> bool:
        """
        执行单个心跳任务（内部方法）

        Args:
            task_name: 任务名称

        Returns:
            是否成功
        """
        if task_name == "sync_memory":
            return _sync_memory_task()
        elif task_name == "health_check":
            return _health_check_task()
        elif task_name == "cleanup":
            return _cleanup_task()
        else:
            logger.warning(f"[Heartbeat] Unknown task: {task_name}")
            return False
    
    def get_last_run_stats(self) -> Optional[Dict[str, Any]]:
        """获取上次运行统计"""
        return self._last_run_stats
    
    # ------------------------------------------------------------------------
    # 心跳记录持久化
    # ------------------------------------------------------------------------
    
    @staticmethod
    def get_memory_file_path(date: Optional[str] = None) -> str:
        """
        获取每日记忆文件路径
        
        Args:
            date: 日期字符串，格式 YYYY-MM-DD，默认为今天
            
        Returns:
            memory 文件路径
        """
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")
        
        # OpenClaw workspace 路径
        workspace = os.path.expanduser("~/.openclaw/workspace")
        return os.path.join(workspace, "memory", f"{date}.md")
    
    def append_heartbeat_to_memory(
        self, 
        stats: Optional[Dict[str, Any]] = None,
        cron_total: Optional[int] = None,
        cron_errors: Optional[int] = None,
        note: str = "—"
    ) -> bool:
        """
        将心跳统计追加到每日记忆文件
        
        与 heartbeat_check.sh 使用相同的表格格式：
        | 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |
        
        Args:
            stats: 心跳统计数据，如果为 None 则使用上次运行结果
            cron_total: Cron 任务总数（None 则尝试自动获取）
            cron_errors: Cron 错误数（None 则尝试自动获取）
            note: 备注信息
            
        Returns:
            是否成功
        """
        if stats is None:
            stats = self._last_run_stats
        
        if not stats:
            logger.warning("[Heartbeat] No stats to append")
            return False
        
        try:
            memory_path = self.get_memory_file_path()
            
            # 确保目录存在
            os.makedirs(os.path.dirname(memory_path), exist_ok=True)
            
            # 构建心跳记录行
            timestamp = datetime.now().strftime("%H:%M")
            backend_status = "healthy" if stats.get("failed", 0) == 0 else "unhealthy"
            
            # 尝试获取 Cron 统计（如果未提供）
            if cron_total is None or cron_errors is None:
                cron_total, cron_errors = self._get_cron_stats()
            
            heartbeat_line = f"| {timestamp} | {backend_status} | {cron_total} | {cron_errors} | {note} |"
            
            # 检查文件是否存在
            if not os.path.exists(memory_path):
                # 创建新文件（简单header）
                content = f"# {datetime.now().strftime('%Y-%m-%d')} 日志\n\n"
                content += "## 系统心跳记录\n\n"
                content += "| 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |\n"
                content += "|--------|----------|------------|--------|------|\n"
                content += heartbeat_line + "\n"
            else:
                # 追加到现有文件
                with open(memory_path, "r", encoding="utf-8") as f:
                    content = f.read()
                
                # 如果文件没有心跳表头，先添加
                # 使用 heartbeat_check.sh 相同的标题
                if "## 系统心跳记录" not in content:
                    content += "\n---\n\n"
                    content += "## 系统心跳记录\n\n"
                    content += "| 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |\n"
                    content += "|--------|----------|------------|--------|------|\n"
                
                content += heartbeat_line + "\n"
            
            with open(memory_path, "w", encoding="utf-8") as f:
                f.write(content)
            
            logger.info(f"[Heartbeat] Appended to {memory_path}")
            return True
            
        except Exception as e:
            logger.error(f"[Heartbeat] Failed to append to memory: {e}")
            return False
    
    def _get_cron_stats(self) -> tuple:
        """
        获取 Cron 任务统计
        
        Returns:
            (total_jobs, error_count) 元组
        """
        try:
            import subprocess
            import json
            
            # 调用 openclaw cron list --json
            result = subprocess.run(
                ["openclaw", "cron", "list", "--json"],
                capture_output=True,
                text=True,
                timeout=30
            )
            
            # 提取 JSON 部分（跳过日志输出）
            output = result.stdout
            json_start = output.find("{")
            if json_start == -1:
                return ("?", 0)
            
            json_data = json.loads(output[json_start:])
            
            total = json_data.get("total", 0)
            jobs = json_data.get("jobs", [])
            errors = sum(1 for j in jobs if j.get("state", {}).get("lastRunStatus") == "error")
            
            return (total, errors)
            
        except Exception as e:
            logger.error(f"[Heartbeat] Failed to get cron stats: {e}")
            return ("?", 0)
    
    def check_cron_health(self, include_details: bool = False) -> Dict[str, Any]:
        """
        检查 Cron 任务健康状态
        
        获取所有 cron 任务的详细状态，识别错误状态的任务，
        并返回健康报告。
        
        Args:
            include_details: 是否包含每个任务的详细信息
            
        Returns:
            健康报告字典，包含：
            - total: 总任务数
            - healthy: 健康任务数
            - error: 错误任务数
            - running: 运行中任务数
            - ok: 正常任务数
            - error_jobs: 错误任务列表（简要）
            - jobs: 所有任务详情（仅当 include_details=True）
        """
        import subprocess
        import json
        
        report = {
            "total": 0,
            "healthy": 0,
            "error": 0,
            "running": 0,
            "ok": 0,
            "error_jobs": [],
            "jobs": []
        }
        
        try:
            # 调用 openclaw cron list --json
            result = subprocess.run(
                ["openclaw", "cron", "list", "--json"],
                capture_output=True,
                text=True,
                timeout=30
            )
            
            # 提取 JSON 部分（跳过日志输出）
            output = result.stdout
            json_start = output.find("{")
            if json_start == -1:
                logger.warning("[Heartbeat] No JSON in cron list output")
                return report
            
            json_data = json.loads(output[json_start:])
            jobs = json_data.get("jobs", [])
            report["total"] = len(jobs)
            
            for job in jobs:
                job_id = job.get("id", "unknown")
                job_name = job.get("name", "unknown")
                state = job.get("state", {})
                last_status = state.get("lastRunStatus", "unknown")
                
                # 统计各状态数量
                if last_status == "error":
                    report["error"] += 1
                    report["error_jobs"].append({
                        "id": job_id,
                        "name": job_name,
                        "status": last_status
                    })
                elif last_status == "running":
                    report["running"] += 1
                elif last_status == "ok":
                    report["ok"] += 1
                
                # 计算健康数（非 error 状态）
                if last_status != "error":
                    report["healthy"] += 1
                
                # 详细信息（可选）
                if include_details:
                    report["jobs"].append({
                        "id": job_id,
                        "name": job_name,
                        "status": last_status,
                        "next_run": state.get("nextRunAt"),
                        "last_run": state.get("lastRunAt")
                    })
            
            logger.info(f"[Heartbeat] Cron health: {report['healthy']}/{report['total']} healthy, "
                  f"{report['error']} errors, {report['running']} running")
            
        except Exception as e:
            logger.error(f"[Heartbeat] Failed to check cron health: {e}")
        
        return report
    
    def get_cron_error_summary(self) -> str:
        """
        获取 Cron 错误摘要字符串
        
        用于日志输出或心跳记录。
        
        Returns:
            格式化的错误摘要，如 "4 errors: Slot4, Slot5, Slot6, Slot11"
        """
        report = self.check_cron_health(include_details=False)
        
        if report["error"] == 0:
            return "0 errors"
        
        error_names = [j["name"].replace("[", "").replace("]", "").split()[0] 
                       for j in report["error_jobs"]]
        error_names = [n[:20] + "..." if len(n) > 20 else n for n in error_names]
        
        return f"{report['error']} errors: {', '.join(error_names)}"
    
    def check_backend_health(
        self,
        backend_url: Optional[str] = None,
        timeout_seconds: int = 5,
        include_details: bool = False
    ) -> Dict[str, Any]:
        """
        检查后端服务健康状态
        
        这是一个公共 API 方法，供外部系统（监控面板、API调用）使用。
        与内部 _health_check_task() 不同，这个方法返回详细的健康报告。
        
        Args:
            backend_url: 后端健康检查 URL，如果为 None 则依次尝试本地和远程
            timeout_seconds: 单个检查的超时时间（秒）
            include_details: 是否包含详细的检查项结果
        
        Returns:
            健康报告字典，包含：
            - status: "healthy" / "unhealthy" / "degraded" / "error"
            - backend: {"url", "response", "status", "duration_ms"}
            - database: {"status", "duration_ms"}（仅当 include_details=True）
            - scheduler: {"status", "running"}（仅当 include_details=True）
            - timestamp: ISO 格式的时间戳
            - duration_ms: 总检查耗时
            - details: 详细检查项列表（仅当 include_details=True）
        """
        import subprocess
        import time
        
        start_time = time.time()
        timestamp = datetime.now().isoformat()
        
        report = {
            "status": "unhealthy",
            "backend": {
                "url": backend_url or "auto",
                "response": None,
                "status": "unknown",
                "duration_ms": 0
            },
            "timestamp": timestamp,
            "duration_ms": 0
        }
        
        if include_details:
            report["database"] = {"status": "unknown", "duration_ms": 0}
            report["scheduler"] = {"status": "unknown", "running": False}
            report["details"] = []
        
        # 1. 检查后端 API 响应
        urls_to_check = []
        if backend_url:
            urls_to_check = [backend_url]
        else:
            # 默认：先检查本地，再检查远程
            urls_to_check = [
                "http://localhost:8080/health",
                "https://feclaw.chat/health"
            ]
        
        backend_healthy = False
        for url in urls_to_check:
            try:
                check_start = time.time()
                response = subprocess.run(
                    ["curl", "-s", "--max-time", str(timeout_seconds), url],
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds + 1
                )
                check_duration = int((time.time() - check_start) * 1000)
                
                response_text = response.stdout.strip()
                if "healthy" in response_text.lower() or response_text == "":
                    backend_healthy = True
                    report["backend"]["url"] = url
                    report["backend"]["response"] = response_text[:100] if response_text else "OK"
                    report["backend"]["status"] = "healthy"
                    report["backend"]["duration_ms"] = check_duration
                    break
                else:
                    report["backend"]["url"] = url
                    report["backend"]["response"] = response_text[:100]
                    report["backend"]["status"] = "unhealthy"
                    report["backend"]["duration_ms"] = check_duration
                    
            except subprocess.TimeoutExpired:
                report["backend"]["status"] = "timeout"
                report["backend"]["duration_ms"] = timeout_seconds * 1000
            except Exception as e:
                report["backend"]["status"] = "error"
                report["backend"]["response"] = str(e)[:100]
        
        # 2. 检查数据库连接（如果 include_details=True）
        if include_details:
            try:
                db_start = time.time()
                db = SessionLocal()
                from sqlalchemy import text
                db.execute(text("SELECT 1"))
                db.close()
                db_duration = int((time.time() - db_start) * 1000)
                
                report["database"]["status"] = "healthy"
                report["database"]["duration_ms"] = db_duration
                report["details"].append({
                    "name": "database",
                    "status": "healthy",
                    "duration_ms": db_duration
                })
            except Exception as e:
                report["database"]["status"] = "error"
                report["database"]["error"] = str(e)[:100]
                report["details"].append({
                    "name": "database",
                    "status": "error",
                    "error": str(e)[:100]
                })
            
            # 3. 检查调度器状态
            try:
                from services.scheduler_service import _scheduler
                if _scheduler and _scheduler.running:
                    report["scheduler"]["status"] = "healthy"
                    report["scheduler"]["running"] = True
                    report["details"].append({
                        "name": "scheduler",
                        "status": "healthy",
                        "running": True
                    })
                else:
                    report["scheduler"]["status"] = "not_running"
                    report["scheduler"]["running"] = False
                    report["details"].append({
                        "name": "scheduler",
                        "status": "not_running",
                        "running": False
                    })
            except ImportError:
                report["scheduler"]["status"] = "not_available"
                report["scheduler"]["running"] = False
                report["details"].append({
                    "name": "scheduler",
                    "status": "not_available"
                })
        
        # 计算总耗时和最终状态
        total_duration = int((time.time() - start_time) * 1000)
        report["duration_ms"] = total_duration
        
        # 确定最终状态
        if backend_healthy:
            if include_details:
                # 如果有详细检查，综合判断
                db_ok = report["database"]["status"] == "healthy"
                scheduler_ok = report["scheduler"]["status"] in ("healthy", "not_available")
                
                if db_ok and scheduler_ok:
                    report["status"] = "healthy"
                elif db_ok or backend_healthy:
                    report["status"] = "degraded"
                else:
                    report["status"] = "unhealthy"
            else:
                report["status"] = "healthy"
        else:
            report["status"] = "unhealthy"
        
        logger.info(f"[Heartbeat] Backend health: {report['status']} ({total_duration}ms)")
        return report
    
    def get_backend_health_summary(self) -> str:
        """
        获取后端健康摘要字符串
        
        用于日志输出或心跳记录。
        
        Returns:
            格式化的健康摘要，如 "healthy (backend OK, 23ms)"
        """
        report = self.check_backend_health(include_details=False)
        
        status = report["status"]
        backend_status = report["backend"]["status"]
        duration = report["duration_ms"]
        
        return f"{status} (backend {backend_status}, {duration}ms)"
    
    def get_task_summary(self) -> str:
        """
        获取心跳任务执行摘要
        
        Returns:
            格式化的任务执行摘要字符串，用于日志或记录
        """
        if not self._last_run_stats:
            return "No heartbeat stats available"
        
        stats = self._last_run_stats
        lines = []
        
        # 整体状态
        total = stats.get("executed", 0)
        succeeded = stats.get("succeeded", 0)
        failed = stats.get("failed", 0)
        timed_out = stats.get("timed_out", 0)
        duration_ms = stats.get("duration_ms", 0)
        
        lines.append(f"Tasks: {succeeded}/{total} succeeded")
        if failed > 0:
            lines.append(f"Failed: {failed}")
        if timed_out > 0:
            lines.append(f"Timed out: {timed_out}")
        lines.append(f"Duration: {duration_ms}ms")
        
        # 详细任务状态
        tasks = stats.get("tasks", [])
        if tasks:
            task_details = []
            for task in tasks:
                name = task.get("name", "unknown")
                status = task.get("status", "unknown")
                duration = task.get("duration_ms", 0)
                error = task.get("error")
                
                status_icon = "✅" if status == "success" else "❌" if status in ("error", "failed") else "⏱️" if status == "timeout" else "❓"
                detail = f"{status_icon} {name} ({duration}ms)"
                if error:
                    detail += f" - {error[:50]}..."
                task_details.append(detail)
            
            lines.append("Details: " + " | ".join(task_details))
        
        return " | ".join(lines)
    
    def append_heartbeat_detail_to_memory(self) -> bool:
        """
        将心跳任务详细结果追加到每日记忆文件
        
        与 append_heartbeat_to_memory 不同，这个方法记录详细的任务执行结果：
        - 每个任务的执行状态
        - 执行耗时
        - 错误信息（如果有）
        
        Returns:
            是否成功
        """
        if not self._last_run_stats:
            logger.warning("[Heartbeat] No stats to append")
            return False
        
        try:
            memory_path = self.get_memory_file_path()
            
            # 确保目录存在
            os.makedirs(os.path.dirname(memory_path), exist_ok=True)
            
            # 构建详细记录
            timestamp = datetime.now().strftime("%H:%M")
            stats = self._last_run_stats
            
            # 格式化任务详情
            tasks = stats.get("tasks", [])
            if not tasks:
                return False
            
            task_lines = []
            for task in tasks:
                name = task.get("name", "unknown")
                status = task.get("status", "unknown")
                duration = task.get("duration_ms", 0)
                error = task.get("error")
                
                status_icon = "✅" if status == "success" else "❌" if status in ("error", "failed") else "⏱️" if status == "timeout" else "❓"
                line = f"  - {name}: {status_icon} {status} ({duration}ms)"
                if error:
                    line += f"\n    Error: {error}"
                task_lines.append(line)
            
            detail_block = f"""
### 心跳任务执行详情 [{timestamp}]

- **执行统计**: {stats.get('succeeded', 0)}/{stats.get('executed', 0)} 成功, 总耗时 {stats.get('duration_ms', 0)}ms
- **任务详情**:
{chr(10).join(task_lines)}

"""
            
            # 追加到文件
            with open(memory_path, "a", encoding="utf-8") as f:
                f.write(detail_block)
            
            logger.info(f"[Heartbeat] Detail appended to {memory_path}")
            return True
            
        except Exception as e:
            logger.error(f"[Heartbeat] Failed to append detail to memory: {e}")
            return False


# ============================================================================
# 模块级函数（保持向后兼容）
# ============================================================================

def load_heartbeat_config() -> Dict[str, Any]:
    """读取心跳配置（模块级兼容函数）"""
    return HeartbeatService.load_heartbeat_config()


def get_heartbeat_config_path() -> str:
    """获取心跳配置文件路径（模块级兼容函数）"""
    return HeartbeatService.get_heartbeat_config_path()


def execute_heartbeat_tasks() -> Dict[str, Any]:
    """
    执行心跳任务列表（模块级兼容函数）
    
    注意：模块级函数不带超时控制，推荐使用 HeartbeatService 类
    """
    service = HeartbeatService()
    return service.execute_heartbeat_tasks()


def get_next_heartbeat_time() -> Optional[datetime]:
    """获取下次心跳执行时间（模块级兼容函数）"""
    return HeartbeatService.get_next_heartbeat_time()


# ============================================================================
# 内部任务实现（保持原有逻辑不变）
# ============================================================================

def _sync_memory_task() -> bool:
    """同步每日记忆到长期记忆"""
    try:
        from services.workspace_service import sync_daily_memory_to_memory

        db = SessionLocal()
        try:
            from models.database import User
            users = db.query(User).all()
            for user in users:
                try:
                    result = sync_daily_memory_to_memory(str(user.id), db)
                    logger.info(f"[Heartbeat] Synced memory for user {user.id}: {result.get('status')}")
                except Exception as e:
                    logger.error(f"[Heartbeat] Error syncing memory for user {user.id}: {e}")
            return True
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[Heartbeat] sync_memory error: {e}")
        return False


def _health_check_task() -> bool:
    """检查服务健康状态"""
    try:
        # 检查数据库连接
        db = SessionLocal()
        try:
            from sqlalchemy import text
            db.execute(text("SELECT 1"))
            logger.info("[Heartbeat] Database: OK")
        finally:
            db.close()

        # 检查调度器状态
        try:
            from services.scheduler_service import _scheduler
            if _scheduler and _scheduler.running:
                logger.info("[Heartbeat] Scheduler: OK")
            else:
                logger.warning("[Heartbeat] Scheduler: Not running")
        except ImportError:
            logger.warning("[Heartbeat] Scheduler: not available")

        return True
    except Exception as e:
        logger.error(f"[Heartbeat] health_check error: {e}")
        return False


def _cleanup_task() -> bool:
    """清理过期数据"""
    try:
        from datetime import timedelta
        from models.database import ScheduledTask

        db = SessionLocal()
        try:
            # 清理已完成超过7天的任务
            cutoff = datetime.now() - timedelta(days=7)
            deleted = db.query(ScheduledTask).filter(
                ScheduledTask.status.in_(["done", "sent", "cancelled"]),
                ScheduledTask.created_at < cutoff
            ).delete()
            db.commit()
            logger.info(f"[Heartbeat] Cleanup: deleted {deleted} old tasks")
            return True
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[Heartbeat] cleanup error: {e}")
        return False
