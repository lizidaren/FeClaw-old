"""
HeartbeatService 单元测试
"""

import pytest
import os
import tempfile
from datetime import datetime
from unittest.mock import patch, MagicMock

from services.heartbeat_service import HeartbeatService


class TestHeartbeatService:
    """HeartbeatService 类测试"""
    
    def test_get_heartbeat_config_path(self):
        """测试配置文件路径"""
        path = HeartbeatService.get_heartbeat_config_path()
        assert path.endswith("heartbeat.md")
        assert ".openclaw/workspace" in path
    
    def test_get_memory_file_path(self):
        """测试记忆文件路径"""
        service = HeartbeatService()
        
        # 默认今天
        path = service.get_memory_file_path()
        today = datetime.now().strftime("%Y-%m-%d")
        assert today in path
        
        # 指定日期
        path = service.get_memory_file_path("2026-04-27")
        assert "2026-04-27" in path
    
    def test_load_heartbeat_config_not_exists(self):
        """测试配置文件不存在时返回默认值"""
        with patch.object(HeartbeatService, 'get_heartbeat_config_path', return_value='/nonexistent/path/heartbeat.md'):
            config = HeartbeatService.load_heartbeat_config()
            assert config["enabled"] == False
            assert config["interval"] == 2
            assert config["tasks"] == []
    
    def test_get_cron_stats(self):
        """测试获取 Cron 统计"""
        service = HeartbeatService()
        total, errors = service._get_cron_stats()
        
        # 返回值应该是数字或 "?"
        assert total in ["?", 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
        assert isinstance(errors, int) or errors == "?"
    
    def test_append_heartbeat_to_memory_new_file(self):
        """测试写入新文件"""
        service = HeartbeatService()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(service, 'get_memory_file_path', return_value=os.path.join(tmpdir, "2026-04-27.md")):
                stats = {"executed": 3, "succeeded": 2, "failed": 1}
                result = service.append_heartbeat_to_memory(stats, cron_total=11, cron_errors=1)
                
                assert result == True
                
                # 验证文件内容
                with open(os.path.join(tmpdir, "2026-04-27.md"), "r") as f:
                    content = f.read()
                
                assert "## 系统心跳记录" in content
                assert "| 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |" in content
                assert "| 11 | 1 |" in content
    
    def test_append_heartbeat_to_memory_existing_file(self):
        """测试追加到现有文件"""
        service = HeartbeatService()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "2026-04-27.md")
            
            # 创建现有文件
            with open(filepath, "w") as f:
                f.write("# 2026-04-27 日志\n\n一些内容\n")
            
            with patch.object(service, 'get_memory_file_path', return_value=filepath):
                stats = {"executed": 3, "succeeded": 3, "failed": 0}
                result = service.append_heartbeat_to_memory(stats, cron_total=10, cron_errors=0, note="测试")
                
                assert result == True
                
                # 验证文件内容
                with open(filepath, "r") as f:
                    content = f.read()
                
                assert "## 系统心跳记录" in content
                assert "| 10 | 0 | 测试 |" in content
    
    def test_append_heartbeat_to_memory_auto_cron_stats(self):
        """测试自动获取 Cron 统计"""
        service = HeartbeatService()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(service, 'get_memory_file_path', return_value=os.path.join(tmpdir, "2026-04-27.md")):
                stats = {"executed": 3, "succeeded": 3, "failed": 0}
                # 不传入 cron_total 和 cron_errors，应该自动获取
                result = service.append_heartbeat_to_memory(stats)
                
                assert result == True


class TestHeartbeatTableFormat:
    """心跳表格格式测试"""
    
    def test_table_format_matches_heartbeat_check_sh(self):
        """测试表格格式与 heartbeat_check.sh 一致"""
        # heartbeat_check.sh 格式：
        # | 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |
        # |--------|----------|------------|--------|------|
        
        service = HeartbeatService()
        
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(service, 'get_memory_file_path', return_value=os.path.join(tmpdir, "2026-04-27.md")):
                stats = {"executed": 3, "succeeded": 2, "failed": 1}
                service.append_heartbeat_to_memory(stats, cron_total=11, cron_errors=1, note="—")
                
                with open(os.path.join(tmpdir, "2026-04-27.md"), "r") as f:
                    content = f.read()
                
                # 验证表头格式
                assert "| 时间 | 后端状态 | Cron任务数 | 异常数 | 备注 |" in content
                assert "|--------|----------|------------|--------|------|" in content


class TestHeartbeatTaskSummary:
    """心跳任务摘要测试"""
    
    def test_get_task_summary_no_stats(self):
        """测试没有统计时返回默认消息"""
        service = HeartbeatService()
        summary = service.get_task_summary()
        assert summary == "No heartbeat stats available"
    
    def test_get_task_summary_with_stats(self):
        """测试有统计时的摘要格式"""
        service = HeartbeatService()
        service._last_run_stats = {
            "executed": 3,
            "succeeded": 2,
            "failed": 1,
            "timed_out": 0,
            "duration_ms": 150,
            "tasks": [
                {"name": "sync_memory", "status": "success", "duration_ms": 50},
                {"name": "health_check", "status": "success", "duration_ms": 30},
                {"name": "cleanup", "status": "failed", "duration_ms": 70, "error": "Some error"}
            ]
        }
        
        summary = service.get_task_summary()
        
        assert "2/3 succeeded" in summary
        assert "150ms" in summary
        assert "sync_memory" in summary
        assert "✅" in summary
        assert "❌" in summary
    
    def test_append_heartbeat_detail_to_memory(self):
        """测试追加详细任务结果到记忆文件"""
        service = HeartbeatService()
        service._last_run_stats = {
            "executed": 2,
            "succeeded": 2,
            "failed": 0,
            "timed_out": 0,
            "duration_ms": 100,
            "tasks": [
                {"name": "sync_memory", "status": "success", "duration_ms": 50},
                {"name": "health_check", "status": "success", "duration_ms": 50}
            ]
        }
        
        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "2026-04-28.md")
            
            # 创建现有文件
            with open(filepath, "w") as f:
                f.write("# 2026-04-28 日志\n\n")
            
            with patch.object(service, 'get_memory_file_path', return_value=filepath):
                result = service.append_heartbeat_detail_to_memory()
                
                assert result == True
                
                # 验证文件内容
                with open(filepath, "r") as f:
                    content = f.read()
                
                assert "### 心跳任务执行详情" in content
                assert "2/2 成功" in content
                assert "sync_memory" in content
                assert "health_check" in content


class TestCronHealthCheck:
    """Cron 健康检查测试"""
    
    def test_check_cron_health_returns_dict(self):
        """测试 check_cron_health 返回字典"""
        service = HeartbeatService()
        report = service.check_cron_health()
        
        assert isinstance(report, dict)
        assert "total" in report
        assert "healthy" in report
        assert "error" in report
        assert "running" in report
        assert "ok" in report
        assert "error_jobs" in report
    
    def test_check_cron_health_includes_details(self):
        """测试 include_details=True 时返回详细信息"""
        service = HeartbeatService()
        report = service.check_cron_health(include_details=True)
        
        assert "jobs" in report
        assert isinstance(report["jobs"], list)
    
    def test_check_cron_health_no_details_by_default(self):
        """测试默认不返回详细信息"""
        service = HeartbeatService()
        report = service.check_cron_health(include_details=False)
        
        assert report["jobs"] == []
    
    def test_get_cron_error_summary_no_errors(self):
        """测试无错误时的摘要"""
        service = HeartbeatService()
        
        # Mock check_cron_health 返回无错误
        with patch.object(service, 'check_cron_health', return_value={
            "total": 10,
            "healthy": 10,
            "error": 0,
            "running": 0,
            "ok": 10,
            "error_jobs": [],
            "jobs": []
        }):
            summary = service.get_cron_error_summary()
            assert summary == "0 errors"
    
    def test_get_cron_error_summary_with_errors(self):
        """测试有错误时的摘要"""
        service = HeartbeatService()
        
        # Mock check_cron_health 返回有错误
        with patch.object(service, 'check_cron_health', return_value={
            "total": 11,
            "healthy": 7,
            "error": 4,
            "running": 2,
            "ok": 5,
            "error_jobs": [
                {"id": "xxx", "name": "[Slot4] 联网搜索", "status": "error"},
                {"id": "yyy", "name": "[Slot5] compact", "status": "error"}
            ],
            "jobs": []
        }):
            summary = service.get_cron_error_summary()
            assert "4 errors" in summary
            assert "Slot4" in summary or "Slot5" in summary
    
    def test_get_cron_error_summary_truncates_long_names(self):
        """测试长任务名被截断"""
        service = HeartbeatService()
        
        with patch.object(service, 'check_cron_health', return_value={
            "total": 1,
            "healthy": 0,
            "error": 1,
            "running": 0,
            "ok": 0,
            "error_jobs": [
                {"id": "xxx", "name": "[VeryLongTaskNameThatExceedsTwentyCharacters]", "status": "error"}
            ],
            "jobs": []
        }):
            summary = service.get_cron_error_summary()
            assert "..." in summary


class TestBackendHealthCheck:
    """后端健康检查测试"""
    
    def test_check_backend_health_returns_dict(self):
        """测试 check_backend_health 返回字典"""
        service = HeartbeatService()
        report = service.check_backend_health()
        
        assert isinstance(report, dict)
        assert "status" in report
        assert "backend" in report
        assert "timestamp" in report
        assert "duration_ms" in report
        
        # backend 字段结构
        assert "url" in report["backend"]
        assert "status" in report["backend"]
        assert "duration_ms" in report["backend"]
    
    def test_check_backend_health_default_urls(self):
        """测试默认 URL 检查逻辑"""
        service = HeartbeatService()
        report = service.check_backend_health()
        
        # 默认应该尝试本地或远程
        assert report["backend"]["url"] in [
            "http://localhost:8080/health",
            "https://feclaw.chat/health",
            "auto"
        ]
    
    def test_check_backend_health_custom_url(self):
        """测试自定义 URL"""
        service = HeartbeatService()
        report = service.check_backend_health(backend_url="https://example.com/health")
        
        assert report["backend"]["url"] == "https://example.com/health"
    
    def test_check_backend_health_include_details(self):
        """测试 include_details=True 时返回详细信息"""
        service = HeartbeatService()
        report = service.check_backend_health(include_details=True)
        
        assert "database" in report
        assert "scheduler" in report
        assert "details" in report
        assert isinstance(report["details"], list)
        
        # database 字段结构
        assert "status" in report["database"]
        
        # scheduler 字段结构
        assert "status" in report["scheduler"]
        assert "running" in report["scheduler"]
    
    def test_check_backend_health_no_details_by_default(self):
        """测试默认不返回详细信息"""
        service = HeartbeatService()
        report = service.check_backend_health(include_details=False)
        
        # 不应该包含详细信息
        assert "database" not in report
        assert "scheduler" not in report
        assert "details" not in report
    
    def test_check_backend_health_status_values(self):
        """测试状态值有效性"""
        service = HeartbeatService()
        report = service.check_backend_health()
        
        # status 应该是有效值之一
        valid_statuses = ["healthy", "unhealthy", "degraded", "error"]
        assert report["status"] in valid_statuses
        
        # backend.status 应该是有效值之一
        valid_backend_statuses = ["healthy", "unhealthy", "timeout", "error", "unknown"]
        assert report["backend"]["status"] in valid_backend_statuses
    
    def test_get_backend_health_summary(self):
        """测试后端健康摘要格式"""
        service = HeartbeatService()
        
        # Mock check_backend_health 返回健康状态
        with patch.object(service, 'check_backend_health', return_value={
            "status": "healthy",
            "backend": {"url": "test", "status": "healthy", "duration_ms": 100},
            "timestamp": "2026-05-10T04:00:00",
            "duration_ms": 123
        }):
            summary = service.get_backend_health_summary()
            assert "healthy" in summary
            assert "backend" in summary
    
    def test_get_backend_health_summary_unhealthy(self):
        """测试不健康状态的摘要"""
        service = HeartbeatService()
        
        with patch.object(service, 'check_backend_health', return_value={
            "status": "unhealthy",
            "backend": {"url": "test", "status": "timeout", "response": None, "duration_ms": 5000},
            "timestamp": "2026-05-10T04:00:00",
            "duration_ms": 5000
        }):
            summary = service.get_backend_health_summary()
            assert "unhealthy" in summary
            assert "timeout" in summary
