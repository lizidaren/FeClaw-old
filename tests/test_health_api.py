"""
健康检查 API 测试
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock

from main import app
from services.heartbeat_service import HeartbeatService


client = TestClient(app)


class TestHealthAPI:
    """健康检查 API 测试"""
    
    def test_backend_health_endpoint_exists(self):
        """测试后端健康检查端点存在"""
        response = client.get("/api/v0.2/health/backend")
        # 不应该返回 404
        assert response.status_code != 404
    
    def test_backend_health_returns_dict(self):
        """测试后端健康检查返回字典"""
        response = client.get("/api/v0.2/health/backend")
        assert response.status_code == 200
        data = response.json()
        
        assert isinstance(data, dict)
        assert "status" in data
        assert "backend" in data
        assert "timestamp" in data
        assert "duration_ms" in data
    
    def test_backend_health_valid_status(self):
        """测试后端健康状态值有效"""
        response = client.get("/api/v0.2/health/backend")
        data = response.json()
        
        valid_statuses = ["healthy", "unhealthy", "degraded", "error"]
        assert data["status"] in valid_statuses
    
    def test_backend_health_include_details(self):
        """测试 include_details 参数"""
        response = client.get("/api/v0.2/health/backend?include_details=true")
        data = response.json()
        
        # 应该包含详细信息
        assert "database" in data
        assert "scheduler" in data
        assert "details" in data
    
    def test_backend_health_no_details_by_default(self):
        """测试默认不包含详细信息"""
        response = client.get("/api/v0.2/health/backend")
        data = response.json()
        
        # 不应该包含详细信息
        assert "database" not in data
        assert "scheduler" not in data
        assert "details" not in data
    
    def test_backend_health_custom_url(self):
        """测试自定义 URL 参数"""
        response = client.get("/api/v0.2/health/backend?backend_url=https://example.com/health")
        data = response.json()
        
        assert data["backend"]["url"] == "https://example.com/health"
    
    def test_cron_health_endpoint_exists(self):
        """测试 Cron 健康检查端点存在"""
        response = client.get("/api/v0.2/health/cron")
        # 不应该返回 404
        assert response.status_code != 404
    
    def test_cron_health_returns_dict(self):
        """测试 Cron 健康检查返回字典"""
        response = client.get("/api/v0.2/health/cron")
        assert response.status_code == 200
        data = response.json()
        
        assert isinstance(data, dict)
        assert "total" in data
        assert "healthy" in data
        assert "error" in data
        assert "error_jobs" in data
    
    def test_cron_health_include_details(self):
        """测试 include_details 参数"""
        response = client.get("/api/v0.2/health/cron?include_details=true")
        data = response.json()
        
        assert "jobs" in data
        assert isinstance(data["jobs"], list)
    
    def test_cron_health_no_details_by_default(self):
        """测试默认不包含详细信息"""
        response = client.get("/api/v0.2/health/cron")
        data = response.json()
        
        assert data["jobs"] == []
    
    def test_full_health_endpoint_exists(self):
        """测试综合健康检查端点存在"""
        response = client.get("/api/v0.2/health/full")
        # 不应该返回 404
        assert response.status_code != 404
    
    def test_full_health_returns_dict(self):
        """测试综合健康检查返回字典"""
        response = client.get("/api/v0.2/health/full")
        assert response.status_code == 200
        data = response.json()
        
        assert isinstance(data, dict)
        assert "status" in data
        assert "backend" in data
        assert "cron" in data
        assert "summary" in data
    
    def test_full_health_valid_status(self):
        """测试综合健康状态值有效"""
        response = client.get("/api/v0.2/health/full")
        data = response.json()
        
        valid_statuses = ["healthy", "unhealthy", "degraded", "error"]
        assert data["status"] in valid_statuses
    
    def test_full_health_summary_structure(self):
        """测试综合健康摘要结构"""
        response = client.get("/api/v0.2/health/full")
        data = response.json()
        
        summary = data["summary"]
        assert "backend_status" in summary
        assert "cron_errors" in summary
        assert "cron_total" in summary
        assert "recommendation" in summary
    
    def test_heartbeat_stats_endpoint_exists(self):
        """测试心跳统计端点存在"""
        response = client.get("/api/v0.2/heartbeat/stats")
        # 不应该返回 404
        assert response.status_code != 404
    
    def test_heartbeat_stats_returns_dict(self):
        """测试心跳统计返回字典"""
        response = client.get("/api/v0.2/heartbeat/stats")
        assert response.status_code == 200
        data = response.json()
        
        assert isinstance(data, dict)
        assert "status" in data
    
    def test_heartbeat_config_endpoint_exists(self):
        """测试心跳配置端点存在"""
        response = client.get("/api/v0.2/heartbeat/config")
        # 不应该返回 404
        assert response.status_code != 404
    
    def test_heartbeat_config_returns_dict(self):
        """测试心跳配置返回字典"""
        response = client.get("/api/v0.2/heartbeat/config")
        assert response.status_code == 200
        data = response.json()
        
        assert isinstance(data, dict)
        assert "config" in data
        assert "config_path" in data


class TestHealthRecommendation:
    """健康建议测试"""
    
    def test_healthy_recommendation(self):
        """测试健康状态的建议"""
        from routers.health import _get_health_recommendation
        
        recommendation = _get_health_recommendation("healthy", "healthy", 0)
        assert "正常" in recommendation
    
    def test_degraded_cron_errors_recommendation(self):
        """测试 degraded 状态（Cron 错误）的建议"""
        from routers.health import _get_health_recommendation
        
        recommendation = _get_health_recommendation("degraded", "healthy", 3)
        assert "错误" in recommendation or "Cron" in recommendation
    
    def test_unhealthy_recommendation(self):
        """测试 unhealthy 状态的建议"""
        from routers.health import _get_health_recommendation
        
        recommendation = _get_health_recommendation("unhealthy", "unhealthy", 0)
        assert "异常" in recommendation or "检查" in recommendation