"""
分享链接服务 - 创建安全的文件分享链接
token 使用 share_hash 引用路径，不在 token 中暴露 vfs_path 明文
"""
import hashlib
import hmac
import json
import time
import base64
import logging
from datetime import datetime
from typing import Optional
from config import settings

logger = logging.getLogger(__name__)

# HMAC 签名密钥（派生自 JWT_SECRET）
_SHARE_SECRET = hashlib.sha256(f"share:{settings.JWT_SECRET}".encode()).digest()

# 友好短链用词库（3 字组合 → 8M 空间，按中文排列工整）
_SHARE_WORDS = [
    "春风", "夏雨", "秋叶", "冬雪", "明月", "星辰", "朝阳", "晚霞",
    "青山", "碧水", "白云", "蓝天", "大海", "小溪", "森林", "草原",
    "梅花", "兰花", "竹影", "菊花", "松涛", "杨柳", "桃花", "荷花",
    "飞鸟", "游鱼", "蝴蝶", "蜻蜓", "燕子", "白鹭", "黄鹂", "孔雀",
    "珍珠", "玉石", "金桂", "银霜", "彩虹", "闪电", "云雾", "冰晶",
    "书香", "墨韵", "琴声", "棋局", "诗画", "酒歌", "茶香", "花影",
    "田野", "麦浪", "稻香", "果园", "竹林", "松柏", "枫叶", "海棠",
    "白鹭", "翠鸟", "杜鹃", "鹦鹉", "天鹅", "海鸥", "鸳鸯", "孔雀",
    "长城", "泰山", "黄河", "长江", "西湖", "桂林", "丽江", "敦煌",
    "凤凰", "麒麟", "白鹤", "神龙", "朱雀", "玄武", "青鸾", "鲲鹏",
    "阳光", "雨露", "微风", "薄雾", "霜降", "雪舞", "雷鸣", "虹桥",
    "琴棋", "书画", "诗词", "歌赋", "笔墨", "纸砚", "管弦", "丝竹",
    "四季", "春秋", "冬夏", "日夜", "朝夕", "晨昏", "子午", "寅卯",
    "山水", "风云", "日月", "星河", "天地", "乾坤", "宇宙", "苍穹",
    "红梅", "绿竹", "金菊", "紫薇", "玉兰", "海棠", "丁香", "芙蓉",
    "锦绣", "繁华", "清幽", "雅致", "古朴", "端庄", "秀丽", "明媚",
    "蛟龙", "彩凤", "仙鹤", "灵龟", "麒麟", "鹓鶵", "鸑鷟", "华虫",
    "梧桐", "银杏", "桂花", "茉莉", "杜鹃", "蔷薇", "牡丹", "芍药",
    "松柏", "翠竹", "腊梅", "水仙", "幽兰", "秋菊", "春桃", "夏莲",
    "晨曦", "暮色", "星光", "月色", "云霞", "烟雨", "雾凇", "霜花",
    "鸿雁", "锦鲤", "彩蝶", "流萤", "知了", "蟋蟀", "蝈蝈", "螳螂",
    "琥珀", "玛瑙", "珊瑚", "翡翠", "琉璃", "水晶", "钻石", "珍珠",
    "瑶池", "蓬莱", "方丈", "瀛洲", "昆仑", "天山", "峨眉", "普陀",
    "太极", "八卦", "五行", "阴阳", "三才", "四象", "六合", "七星",
    "琉璃", "璎珞", "玉佩", "金簪", "银钗", "铜镜", "瓷瓶", "玉壶",
    "碧螺", "龙井", "毛尖", "普洱", "铁观", "大红", "金骏", "银针",
]

# 确定词库大小
_SHARE_WORDS_COUNT = len(_SHARE_WORDS)
# 组合数: 200^3 = 8,000,000，碰撞概率极低


def _generate_slug() -> str:
    """生成 3 词中文友好短链，如 '春风-明月-星辰'"""
    import random
    w1 = _SHARE_WORDS[random.randint(0, _SHARE_WORDS_COUNT - 1)]
    w2 = _SHARE_WORDS[random.randint(0, _SHARE_WORDS_COUNT - 1)]
    w3 = _SHARE_WORDS[random.randint(0, _SHARE_WORDS_COUNT - 1)]
    return f"{w1}-{w2}-{w3}"


def _slug_exists(db, slug: str) -> bool:
    """检查 slug 是否已被占用"""
    from models.database import ShareMapping
    return db.query(ShareMapping).filter(ShareMapping.slug == slug).first() is not None


def get_unique_slug(db) -> str:
    """生成不重复的友好短链（碰撞时重试，无限循环概率 ≈ 0）"""
    for _ in range(10):
        slug = _generate_slug()
        if not _slug_exists(db, slug):
            return slug
    # 极低概率：连续 10 次碰撞，用时间戳做后缀兜底
    import time
    return f"{_generate_slug()}-{int(time.time()) % 10000}"


def _compute_share_hash(vfs_path: str) -> str:
    """计算 vfs_path 的 HMAC 引用标识（不暴露路径明文）"""
    return hmac.new(_SHARE_SECRET, vfs_path.encode(), hashlib.sha256).hexdigest()[:16]


def _encode_share_token(share_hash: str, expires_at: int) -> str:
    """编码分享 token：base64(expires_at|share_hash|signature)"""
    payload = f"{expires_at}|{share_hash}"
    sig = hmac.new(_SHARE_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:16]
    token = f"{expires_at}|{share_hash}|{sig}"
    return base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")


def decode_share_token(token: str, db=None) -> Optional[str]:
    """解码分享 token，验证签名和过期时间，从 DB 查 vfs_path 或返回 None"""
    from models.database import ShareMapping, SessionLocal

    try:
        # 补齐 base64 padding
        padding = 4 - len(token) % 4
        if padding != 4:
            token += "=" * padding
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.rsplit("|", 2)
        if len(parts) != 3:
            return None
        expires_at_str, share_hash, sig = parts
        expires_at = int(expires_at_str)

        # 校验过期
        if time.time() > expires_at:
            return None

        # 校验签名
        payload = f"{expires_at}|{share_hash}"
        expected_sig = hmac.new(_SHARE_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:16]
        if not hmac.compare_digest(sig, expected_sig):
            return None

        # 从 DB 查找 vfs_path（share_hash 为 HMAC 引用，不暴露路径明文）
        should_close = db is None
        if db is None:
            db = SessionLocal()
        try:
            mapping = db.query(ShareMapping).filter(
                ShareMapping.share_hash == share_hash
            ).first()
            if mapping:
                return mapping.vfs_path
        finally:
            if should_close:
                db.close()

        return None
    except Exception:
        return None


def create_share_link(
    vfs_path: str = "",
    mode: str = "share",
    password: Optional[str] = None,
    user_id: Optional[str] = None,
    expires_hours: int = 168,
    agent_hash: Optional[str] = None,
    db=None,
) -> Optional[dict]:
    """
    创建文件分享链接

    Args:
        vfs_path: VFS 文件路径
        mode: "share" 生成 token 链接, "path" 直接路径映射
        password: 可选密码保护
        user_id: 用户 ID
        expires_hours: 过期时间（小时）
        agent_hash: Agent 的 4 位 hash
        db: 数据库会话（可选，不传则自动创建）

    Returns:
        {"url": "..."} 或 None
    """
    from models.database import ShareMapping, SessionLocal

    try:
        if mode == "path":
            url = f"https://{settings.FECLAW_STATIC_DOMAIN}/share/{vfs_path.lstrip('/')}"
            return {"url": url}

        # share 模式：用 share_hash 引用 vfs_path，不暴露路径明文
        expires_at = int(time.time()) + expires_hours * 3600
        share_hash = _compute_share_hash(vfs_path)
        token = _encode_share_token(share_hash, expires_at)

        # 持久化到 DB
        should_close = db is None
        if db is None:
            db = SessionLocal()
        try:
            # 生成友好短链 slug
            slug = get_unique_slug(db)
            url = f"https://{settings.FECLAW_DOMAIN}/s/{slug}"

            mapping = ShareMapping(
                user_id=user_id or "",
                agent_hash=agent_hash or "",
                vfs_path=vfs_path,
                share_hash=share_hash,
                slug=slug,
                mode=mode,
                password=password,
                created_at=datetime.utcnow(),
                expires_at=datetime.utcfromtimestamp(expires_at),
            )
            db.add(mapping)
            db.commit()
        finally:
            if should_close:
                db.close()

        if password:
            logger.info(f"Share link with password created for {vfs_path} by {user_id}")
        else:
            logger.info(f"Share link created for {vfs_path} by {user_id}")

        return {"url": url, "token": token, "slug": slug, "expires_at": expires_at}
    except Exception as e:
        logger.error(f"Failed to create share link: {e}")
        return None
