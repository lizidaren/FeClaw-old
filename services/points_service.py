"""
用户积分服务
提供积分查询、扣减、重置等功能
"""

from datetime import date, datetime
from typing import Optional, Tuple
from sqlalchemy.orm import Session

from models.database import UserPoints, AgentUsageLog


# 积分配置
DAILY_POINTS = 100  # 每日发放积分
POINTS_PER_MESSAGE = 1  # 每条消息消耗积分


def get_user_points(user_id: str, db: Session) -> UserPoints:
    """获取用户积分信息"""
    points = db.query(UserPoints).filter(
        UserPoints.user_id == str(user_id)
    ).first()
    
    if not points:
        # 创建新用户积分记录
        points = UserPoints(
            user_id=str(user_id),
            daily_points=DAILY_POINTS,
            used_today=0,
            last_reset=date.today()
        )
        db.add(points)
        db.commit()
        db.refresh(points)
    
    return points


def check_and_use_points(user_id: str, db: Session) -> Tuple[bool, int]:
    """
    检查并使用积分
    返回: (是否成功, 剩余积分)
    """
    points = get_user_points(user_id, db)
    
    # 检查是否需要重置
    _check_daily_reset(points, db)
    
    # 检查是否有可用积分
    remaining = points.daily_points - points.used_today
    if remaining <= 0:
        return False, 0
    
    # 扣减积分
    points.used_today += POINTS_PER_MESSAGE
    db.commit()
    
    return True, points.daily_points - points.used_today


def _check_daily_reset(points: UserPoints, db: Session) -> None:
    """检查并执行每日重置"""
    today = date.today()
    
    if points.last_reset is None or points.last_reset < today:
        points.daily_points = DAILY_POINTS
        points.used_today = 0
        points.last_reset = today
        points.updated_at = datetime.utcnow()
        db.commit()


def get_remaining_points(user_id: str, db: Session) -> int:
    """获取剩余可用积分"""
    points = get_user_points(user_id, db)
    _check_daily_reset(points, db)
    return points.daily_points - points.used_today


def add_points(user_id: str, amount: int, db: Session) -> UserPoints:
    """给用户添加积分（奖励等场景）"""
    points = get_user_points(user_id, db)
    points.daily_points += amount
    db.commit()
    db.refresh(points)
    return points


def use_points(user_id: str, amount: int, db: Session) -> Tuple[bool, int]:
    """
    使用指定数量积分
    返回: (是否成功, 剩余积分)
    """
    points = get_user_points(user_id, db)
    _check_daily_reset(points, db)
    
    remaining = points.daily_points - points.used_today
    if remaining < amount:
        return False, remaining
    
    points.used_today += amount
    db.commit()
    
    return True, points.daily_points - points.used_today


def reset_daily_points(db: Session) -> int:
    """
    重置所有用户的每日积分（定时任务调用）
    返回: 重置的用户数量
    """
    today = date.today()
    
    # 只重置昨天及之前重置过的用户
    updated = db.query(UserPoints).filter(
        (UserPoints.last_reset < today) | (UserPoints.last_reset.is_(None))
    ).update({
        UserPoints.daily_points: DAILY_POINTS,
        UserPoints.used_today: 0,
        UserPoints.last_reset: today,
        UserPoints.updated_at: datetime.utcnow()
    })
    
    db.commit()
    return updated


def log_usage(
    user_id: str,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: bool,
    cost_yuan: float,
    db: Session
) -> AgentUsageLog:
    """记录AI使用量"""
    log = AgentUsageLog(
        user_id=str(user_id),
        provider=provider,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached=cached,
        cost_yuan=cost_yuan
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return log


def get_user_usage_logs(user_id: str, db: Session, limit: int = 100) -> list:
    """获取用户的用量日志"""
    return db.query(AgentUsageLog).filter(
        AgentUsageLog.user_id == str(user_id)
    ).order_by(AgentUsageLog.created_at.desc()).limit(limit).all()


def get_daily_cost(user_id: str, db: Session) -> float:
    """获取用户今日的AI使用成本"""
    today = date.today()
    logs = db.query(AgentUsageLog).filter(
        AgentUsageLog.user_id == str(user_id),
        AgentUsageLog.created_at >= datetime.combine(today, datetime.min.time())
    ).all()
    
    return sum(log.cost_yuan or 0 for log in logs)
