"""
积分服务 - 用户每日配额管理

提供每日积分自动初始化、重置和原子扣减功能。
每次对话消耗 1 积分，次日自动重置。
"""

import logging
from datetime import date

from sqlalchemy import text
from models.database import SessionLocal, UserPoints
from config import settings

logger = logging.getLogger(__name__)


class PointService:
    """用户积分配额服务"""

    @staticmethod
    def try_deduct(user_id: str) -> bool:
        """原子扣减，返回是否扣减成功。

        自动初始化新用户、重置每日配额、并原子扣减。
        """
        db = SessionLocal()
        try:
            today = date.today()
            points = db.query(UserPoints).filter(UserPoints.user_id == user_id).first()

            if points is None:
                # 新用户首次使用：创建记录，直接扣减 1 并返回 True
                points = UserPoints(
                    user_id=user_id,
                    daily_points=settings.DAILY_FREE_POINTS,
                    used_today=1,
                    last_reset=today,
                )
                db.add(points)
                db.commit()
                return True

            # 单条原子 SQL：CASE WHEN 同时处理跨日重置与非跨日扣减，消除两次事务间的竞态
            result = db.execute(
                text(
                    """
                    UPDATE user_points
                    SET
                        used_today = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN 1
                            ELSE used_today + 1
                        END,
                        last_reset = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN :today
                            ELSE last_reset
                        END,
                        daily_points = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN :daily_free_points
                            ELSE daily_points
                        END
                    WHERE user_id = :uid
                        AND (
                            (last_reset IS NULL OR last_reset < :today)
                            OR used_today < daily_points
                        )
                    """
                ),
                {
                    "uid": user_id,
                    "today": today,
                    "daily_free_points": settings.DAILY_FREE_POINTS,
                },
            )
            db.commit()
            return result.rowcount > 0
        except Exception as e:
            db.rollback()
            logger.error(f"[PointService] try_deduct error for user {user_id}: {e}")
            return False
        finally:
            db.close()
