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
