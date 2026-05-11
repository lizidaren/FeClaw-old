"""
健康检查 API 路由
提供系统健康状态的 REST API 端点
"""

from fastapi import APIRouter, Query, Depends
from typing import Optional

from services.heartbeat_service import HeartbeatService
from utils.auth import get_current_user_optional

router = APIRouter(prefix="/api/v0.2", tags=["Health"])


# 创建全局 HeartbeatService 实例
_heartbeat_service = HeartbeatService()


@router.get("/health/backend")
async def get_backend_health(
    backend_url: Optional[str] = Query(None, description="自定义后端 URL"),
    include_details: bool = Query(False, description="是否包含详细检查项"),
    timeout_seconds: int = Query(5, description="检查超时时间（秒）")
):
    """
    后端健康检查
    
    返回后端服务的健康状态，包括：
    - 后端 API 响应状态
    - 数据库连接状态（include_details=True）
    - 调度器状态（include_details=True）
    
    **状态值：**
    - healthy: 所有组件正常
    - unhealthy: 主要组件异常
    - degraded: 部分组件异常但仍可用
    - error: 检查过程出错
    """
    report = _heartbeat_service.check_backend_health(
        backend_url=backend_url,
        timeout_seconds=timeout_seconds,
        include_details=include_details
    )
    return report


@router.get("/health/cron")
async def get_cron_health(
    include_details: bool = Query(False, description="是否包含每个任务的详细信息")
):
    """
    Cron 任务健康检查
    
    返回所有 Cron 任务的健康状态统计，包括：
    - 总任务数
    - 健康任务数
    - 错误任务数
    - 运行中任务数
    - 错误任务列表
    """
    report = _heartbeat_service.check_cron_health(include_details=include_details)
    return report


@router.get("/health/full")
async def get_full_health(
    backend_url: Optional[str] = Query(None, description="自定义后端 URL"),
    timeout_seconds: int = Query(5, description="检查超时时间（秒）")
):
    """
    综合健康检查
    
    返回后端和 Cron 任务的综合健康状态，包括：
    - 后端健康状态（包含详细检查项）
    - Cron 任务健康状态
    - 综合评估
    
    **综合状态评估规则：**
    - 如果后端和 Cron 都健康 → healthy
    - 如果后端健康但 Cron 有错误 → degraded
    - 如果后端不健康 → unhealthy
    """
    # 后端检查（包含详细）
    backend_report = _heartbeat_service.check_backend_health(
        backend_url=backend_url,
        timeout_seconds=timeout_seconds,
        include_details=True
    )
    
    # Cron 检查
    cron_report = _heartbeat_service.check_cron_health(include_details=False)
    
    # 综合评估
    backend_status = backend_report.get("status", "unknown")
    cron_errors = cron_report.get("error", 0)
    
    if backend_status == "healthy":
        if cron_errors == 0:
            overall_status = "healthy"
        else:
            overall_status = "degraded"
    elif backend_status == "degraded":
        overall_status = "degraded"
    else:
        overall_status = "unhealthy"
    
    return {
        "status": overall_status,
        "backend": backend_report,
        "cron": cron_report,
        "summary": {
            "backend_status": backend_status,
            "cron_errors": cron_errors,
            "cron_total": cron_report.get("total", 0),
            "recommendation": _get_health_recommendation(overall_status, backend_status, cron_errors)
        }
    }


@router.get("/heartbeat/stats")
async def get_heartbeat_stats():
    """
    心跳执行统计
    
    返回最近一次心跳任务执行的统计信息，包括：
    - 执行的任务数
    - 成功/失败/超时数
    - 每个任务的执行结果
    - 总耗时
    """
    stats = _heartbeat_service.get_last_run_stats()
    
    if not stats:
        return {
            "status": "no_data",
            "message": "No heartbeat stats available",
            "summary": _heartbeat_service.get_task_summary()
        }
    
    return {
        "status": "available",
        "stats": stats,
        "summary": _heartbeat_service.get_task_summary()
    }


@router.get("/heartbeat/config")
async def get_heartbeat_config():
    """
    心跳配置
    
    返回心跳服务的配置信息，包括：
    - 是否启用
    - 执行间隔
    - 任务列表
    """
    config = HeartbeatService.load_heartbeat_config()
    next_time = HeartbeatService.get_next_heartbeat_time()
    
    return {
        "config": config,
        "next_run_time": next_time.isoformat() if next_time else None,
        "config_path": HeartbeatService.get_heartbeat_config_path()
    }


def _get_health_recommendation(
    overall_status: str, 
    backend_status: str, 
    cron_errors: int
) -> str:
    """
    根据健康状态生成建议
    
    Args:
        overall_status: 综合状态
        backend_status: 后端状态
        cron_errors: Cron 错误数
        
    Returns:
        建议字符串
    """
    if overall_status == "healthy":
        return "系统运行正常，无需操作"
    
    if overall_status == "degraded":
        if cron_errors > 0:
            return f"Cron 任务有 {cron_errors} 个错误，建议检查错误任务的配置或状态"
        else:
            return "部分组件异常，建议检查后端服务状态"
    
    if overall_status == "unhealthy":
        return "后端服务异常，建议立即检查服务状态和日志"
    
    return "状态未知，建议手动检查"