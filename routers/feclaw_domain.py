"""
FeClaw 域名专用路由

用于 *.feclaw.chat 域名的简化路由：
- / → 主页
- /login → 登录页面
- /initialize → 重定向到 /login（向后兼容）
- /files/ → 文件管理器
- /chat/ → 聊天界面
- /api/xxx → API 接口

所有路由都是简化路径，不带 /api/v0.2/feclaw 前缀。
"""

from typing import Optional
from fastapi import APIRouter, Request, Query, Header
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from services.totp_service import TOTPService
from models.database import SessionLocal
from models.agent_profile import AgentProfile
from models.database import WeChatBinding
from services.storage_service import storage_service

router = APIRouter(tags=["FeClaw 域名路由"])


# ==================== 辅助函数 ====================

def extract_hash_from_host(host: str) -> Optional[str]:
    """从域名提取 agent hash，如 b92d.feclaw.chat → b92d"""
    if not host:
        return None
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[0]) == 4:
        try:
            int(parts[0], 16)
            return parts[0]
        except ValueError:
            pass
    return None


def get_agent_info(agent_hash: str) -> Optional[dict]:
    """获取 Agent 信息"""
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            return None
        
        channels = []
        wechat_binding = db.query(WeChatBinding).filter(WeChatBinding.user_id == agent.user_id).first()
        if wechat_binding:
            channels.append({
                "type": "wechat",
                "name": "微信",
                "status": "已绑定" if wechat_binding.ilink_token else "待绑定"
            })
        
        return {
            "hash": agent.hash,
            "name": agent.name or f"Agent {agent.hash}",
            "user_id": agent.user_id,
            "status": agent.status,
            "created_at": agent.created_at.strftime("%Y-%m-%d %H:%M") if agent.created_at else "未知",
            "initialized_at": agent.initialized_at.strftime("%Y-%m-%d %H:%M") if agent.initialized_at else None,
            "channels": channels
        }
    finally:
        db.close()


async def get_user_from_jwt(authorization: Optional[str] = Header(None)) -> str:
    """从 JWT 获取用户 ID"""
    if not authorization or not authorization.startswith("Bearer "):
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    
    token = authorization[7:]
    result = TOTPService.verify_jwt(token)
    if not result:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    
    return result["user_id"]


# ==================== API 路由 ====================

class TOTPVerifyRequest(BaseModel):
    agent_hash: str
    code: str


class TOTPVerifyResponse(BaseModel):
    token: str
    agent_hash: str
    user_id: int
    expires_at: str


class AgentInfoResponse(BaseModel):
    hash: str
    name: str
    user_id: int
    status: str
    created_at: str
    initialized_at: Optional[str]
    channels: list


class FileInfo(BaseModel):
    name: str
    path: str
    size: int
    type: str
    updated_at: str


class FileListResponse(BaseModel):
    path: str
    files: list


@router.post("/api/totp/verify", response_model=TOTPVerifyResponse)
async def verify_totp(request: TOTPVerifyRequest):
    """验证 TOTP 并签发 JWT"""
    result = TOTPService.verify_agent_totp(request.agent_hash, request.code)
    if not result:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Invalid or expired TOTP code")
    return TOTPVerifyResponse(**result)


@router.get("/api/agent/info", response_model=AgentInfoResponse)
async def get_agent_info_api(agent_hash: str, authorization: Optional[str] = Header(None)):
    """获取 Agent 信息（JWT 鉴权）"""
    user_id = await get_user_from_jwt(authorization)
    
    # 验证用户有权访问该 Agent
    info = get_agent_info(agent_hash)
    if not info:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Agent not found")
    
    # 确保 user_id 匹配
    if str(info["user_id"]) != str(user_id):
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="Access denied")
    
    return AgentInfoResponse(**info)


@router.get("/api/files", response_model=FileListResponse)
async def list_files(path: str = "", authorization: Optional[str] = Header(None)):
    """列出工作区文件（JWT 鉴权）"""
    user_id = await get_user_from_jwt(authorization)
    
    # 使用 storage_service 直接列出（根目录是 feclaw/user_workspaces/{user_id}/）
    prefix = f"feclaw/user_workspaces/{user_id}/{path}".rstrip("/")
    if not prefix.endswith("/"):
        prefix += "/"
    
    objects = storage_service.list_objects(prefix=prefix, max_keys=1000)
    
    files = []
    seen_names = set()
    
    for obj in objects:
        key = obj.get('Key', '')
        rel_path = key[len(prefix):]
        
        if not rel_path:
            continue
        
        # 处理子目录
        if '/' in rel_path:
            dir_name = rel_path.split('/')[0]
            if dir_name and dir_name not in seen_names:
                seen_names.add(dir_name)
                files.append(FileInfo(
                    name=dir_name,
                    path=f"{path}/{dir_name}".strip("/"),
                    size=0,
                    type="dir",
                    updated_at=""
                ))
        else:
            if rel_path not in seen_names:
                seen_names.add(rel_path)
                files.append(FileInfo(
                    name=rel_path,
                    path=f"{path}/{rel_path}".strip("/"),
                    size=obj.get('Size', 0),
                    type="file",
                    updated_at=obj.get('LastModified', '').split('.')[0] if obj.get('LastModified') else ""
                ))
    
    return FileListResponse(path=path, files=files)


# ==================== 文件操作 API ====================

from pydantic import BaseModel as PydanticModel


class FileContentResponse(PydanticModel):
    path: str
    content: str
    size: int


class FileUpdateRequest(PydanticModel):
    content: str


@router.get("/api/file", response_model=FileContentResponse)
async def get_file(path: str, authorization: Optional[str] = Header(None)):
    """获取文件内容"""
    user_id = await get_user_from_jwt(authorization)
    
    # 构建完整路径（根目录是 feclaw/user_workspaces/{user_id}/）
    full_path = f"feclaw/user_workspaces/{user_id}/{path}"
    
    # 读取文件内容
    content = storage_service.get_file_content(full_path)
    if content is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="File not found")
    
    return FileContentResponse(
        path=path,
        content=content.decode('utf-8') if isinstance(content, bytes) else content,
        size=len(content)
    )


@router.put("/api/file")
async def update_file(path: str, request: FileUpdateRequest, authorization: Optional[str] = Header(None)):
    """更新文件内容"""
    user_id = await get_user_from_jwt(authorization)
    
    # 构建完整路径（根目录是 feclaw/user_workspaces/{user_id}/）
    full_path = f"feclaw/user_workspaces/{user_id}/{path}"
    
    # 写入文件
    content_bytes = request.content.encode('utf-8')
    storage_service.put_object(full_path, content_bytes)
    
    return {"status": "success", "path": path, "size": len(content_bytes)}


@router.delete("/api/file")
async def delete_file(path: str, authorization: Optional[str] = Header(None)):
    """删除文件"""
    user_id = await get_user_from_jwt(authorization)

    # 构建完整路径（根目录是 feclaw/user_workspaces/{user_id}/）
    full_path = f"feclaw/user_workspaces/{user_id}/{path}"

    # 删除文件
    success = storage_service.delete_file(full_path)
    if not success:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="File not found")

    return {"status": "deleted", "path": path}


# ==================== 签名 URL API ====================

class SignedUrlRequest(PydanticModel):
    path: str
    operation: str = "upload"  # "upload" | "download"
    expires: int = 3600  # 有效期（秒）

class SignedUrlResponse(PydanticModel):
    url: str
    path: str
    expires_at: str
    method: str  # "PUT" | "GET"

@router.post("/api/file/signed-url", response_model=SignedUrlResponse)
async def get_signed_url(request: SignedUrlRequest, authorization: Optional[str] = Header(None)):
    """
    生成签名 URL（前端直接操作 COS）

    Args:
        request: {path, operation, expires}
        authorization: JWT token

    Returns:
        {url, path, expires_at, method}
    """
    user_id = await get_user_from_jwt(authorization)

    # 构建完整路径
    full_path = f"feclaw/user_workspaces/{user_id}/{request.path}"

    # 安全检查：确保路径在用户工作区内
    if ".." in request.path or request.path.startswith("/"):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid path")

    if request.operation == "upload":
        # 上传签名 URL（PUT）
        signed_url = storage_service.generate_presigned_put_url(full_path, request.expires)
        method = "PUT"
    elif request.operation == "download":
        # 下载签名 URL（GET）
        signed_url = storage_service.generate_presigned_get_url(
            f"https://{storage_service.client._conf._bucket}.cos.{storage_service.client._conf._region}.myqcloud.com/{full_path}",
            request.expires
        )
        method = "GET"
    else:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid operation, must be 'upload' or 'download'")

    if not signed_url:
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Failed to generate signed URL")

    # 计算过期时间
    from datetime import datetime, timedelta
    expires_at = (datetime.utcnow() + timedelta(seconds=request.expires)).strftime("%Y-%m-%dT%H:%M:%SZ")

    return SignedUrlResponse(
        url=signed_url,
        path=request.path,
        expires_at=expires_at,
        method=method
    )


class StsCredentialResponse(PydanticModel):
    credentials: dict
    bucket: str
    region: str
    prefix: str
    base_url: str

@router.get("/api/file/sts-credential", response_model=StsCredentialResponse)
async def get_sts_credential(authorization: Optional[str] = Header(None)):
    """
    获取 STS 临时凭证（前端直接操作 COS）

    返回临时 SecretId、SecretKey、SessionToken
    前端可使用这些凭证直接操作 COS SDK
    """
    user_id = await get_user_from_jwt(authorization)

    result = storage_service.generate_sts_credential(user_id)
    if not result:
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Failed to generate STS credential")

    return StsCredentialResponse(**result)


# ==================== 页面路由 ====================

# FeClaw 介绍页（主域名 feclaw.chat）
LANDING_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw - 智能体网关平台</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #0f0f23 0%, #1a1a2e 100%);
            color: #e0e0e0;
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }
        .container {
            max-width: 800px;
            text-align: center;
        }
        .logo {
            width: 100px;
            height: 100px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border-radius: 24px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 50px;
            margin: 0 auto 30px;
            box-shadow: 0 10px 40px rgba(102, 126, 234, 0.3);
        }
        h1 {
            font-size: 48px;
            margin-bottom: 15px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            background-clip: text;
        }
        .subtitle {
            font-size: 20px;
            color: #888;
            margin-bottom: 40px;
        }
        .description {
            font-size: 16px;
            color: #aaa;
            line-height: 1.8;
            margin-bottom: 50px;
            max-width: 600px;
            margin-left: auto;
            margin-right: auto;
        }
        .btn {
            display: inline-block;
            padding: 16px 40px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            text-decoration: none;
            border-radius: 12px;
            font-size: 18px;
            font-weight: 600;
            transition: all 0.3s;
            box-shadow: 0 4px 20px rgba(102, 126, 234, 0.3);
        }
        .btn:hover {
            transform: translateY(-2px);
            box-shadow: 0 6px 30px rgba(102, 126, 234, 0.4);
        }
        .footer {
            margin-top: 60px;
            font-size: 14px;
            color: #555;
        }
        .status {
            margin-top: 30px;
            padding: 10px 20px;
            background: rgba(39, 174, 96, 0.1);
            border: 1px solid rgba(39, 174, 96, 0.3);
            border-radius: 8px;
            display: inline-block;
            color: #27ae60;
            font-size: 14px;
        }
    </style>
</head>
<body>
    <div class="container">
        <div class="logo">🌊</div>
        <h1>FeClaw</h1>
        <p class="subtitle">智能体网关平台</p>
        <p class="description">
            FeClaw 是一个专注于为学习提供帮助的 Agent 平台。<br>
            在这里，你可以创建自己的 AI 助手，管理对话历史和文件。<br><br>
            🎓 学习辅导<br>
            💬 智能对话<br>
            📁 文件管理<br>
            🔗 多渠道接入（Web、微信）
        </p>
        <a href="/api/oauth/login" class="btn">登录控制台</a>
        <div class="status">✨ 当前内测中</div>
        <div class="footer">
            Powered by FirstEntrance · 开发者: lizidaren
        </div>
    </div>
</body>
</html>
"""


HOME_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script src="/static/js/auth.js"></script>
    <script>
        // 阻塞式检查认证，未认证则不渲染页面
        Auth.checkAuthBeforeRender().then(authenticated => {
            if (!authenticated) {
                // 阻止页面渲染
                document.write('<div style="display:none">');
            }
        });
    </script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw - Agent 控制台</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: #0f0f23;
            color: #e0e0e0;
            min-height: 100vh;
        }
        .header {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            padding: 20px 30px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid #2a2a4a;
        }
        .logo { display: flex; align-items: center; gap: 12px; }
        .logo-icon {
            width: 40px; height: 40px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border-radius: 10px;
            display: flex; align-items: center; justify-content: center;
            font-size: 20px;
        }
        .logo-text h1 { font-size: 20px; color: #fff; }
        .logo-text span { font-size: 12px; color: #888; }
        .container { max-width: 1200px; margin: 0 auto; padding: 30px; }
        .status-card {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            border-radius: 16px; padding: 25px; margin-bottom: 20px;
            border: 1px solid #2a2a4a;
        }
        .status-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; }
        .status-header h2 { font-size: 18px; display: flex; align-items: center; gap: 10px; }
        .status-badge { padding: 4px 12px; border-radius: 20px; font-size: 12px; font-weight: 500; }
        .status-badge.pending { background: #f39c12; color: #000; }
        .status-badge.initialized { background: #27ae60; color: #fff; }
        .info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; }
        .info-item { background: #0f0f1a; padding: 15px; border-radius: 10px; }
        .info-item label { font-size: 12px; color: #888; display: block; margin-bottom: 5px; }
        .info-item .value { font-size: 16px; color: #fff; }
        .section { margin-bottom: 30px; }
        .section h3 { font-size: 16px; margin-bottom: 15px; color: #888; text-transform: uppercase; letter-spacing: 1px; }
        .action-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px; }
        .action-card {
            background: #1a1a2e; border-radius: 12px; padding: 20px;
            border: 1px solid #2a2a4a; text-decoration: none; color: #e0e0e0;
            transition: all 0.2s; display: flex; align-items: center; gap: 15px;
        }
        .action-card:hover { background: #2a2a4a; transform: translateY(-2px); }
        .action-icon { font-size: 24px; }
        .action-text h4 { font-size: 16px; margin-bottom: 5px; }
        .action-text p { font-size: 12px; color: #888; }
        .empty { text-align: center; padding: 40px; color: #888; }
    </style>
</head>
<body>
    <div class="header">
        <div class="logo">
            <div class="logo-icon">🌊</div>
            <div class="logo-text">
                <h1>FeClaw</h1>
                <span id="agentHash">加载中...</span>
            </div>
        </div>
    </div>
    <div class="container">
        <div class="section">
            <h3>📊 Agent 状态</h3>
            <div class="status-card">
                <div class="status-header">
                    <h2><span id="agentName">加载中...</span></h2>
                    <span class="status-badge" id="agentStatus">-</span>
                </div>
                <div class="info-grid">
                    <div class="info-item">
                        <label>Agent ID</label>
                        <div class="value" id="agentId">-</div>
                    </div>
                    <div class="info-item">
                        <label>创建时间</label>
                        <div class="value" id="createdAt">-</div>
                    </div>
                    <div class="info-item">
                        <label>消息渠道</label>
                        <div class="value" id="channels">-</div>
                    </div>
                </div>
            </div>
        </div>
        
        <div class="section">
            <h3>🚀 快捷入口</h3>
            <div class="action-grid">
                <a href="/chat/" class="action-card">
                    <span class="action-icon">💬</span>
                    <div class="action-text">
                        <h4>开始对话</h4>
                        <p>与 Agent 聊天</p>
                    </div>
                </a>
                <a href="/files/" class="action-card">
                    <span class="action-icon">📁</span>
                    <div class="action-text">
                        <h4>文件管理</h4>
                        <p>管理你的文件</p>
                    </div>
                </a>
                <a href="/settings" class="action-card">
                    <span class="action-icon">⚙️</span>
                    <div class="action-text">
                        <h4>配置管理</h4>
                        <p>调整 Agent 配置</p>
                    </div>
                </a>
                <a href="/login" class="action-card">
                    <span class="action-icon">🔐</span>
                    <div class="action-text">
                        <h4>登录验证</h4>
                        <p>验证身份</p>
                    </div>
                </a>
            </div>
        </div>
    </div>
    <script>
        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        
        if (agentHash) {
            document.getElementById('agentHash').textContent = agentHash;
            fetch('/api/agent/info?agent_hash=' + agentHash)
                .then(r => r.json())
                .then(data => {
                    document.getElementById('agentName').textContent = data.name;
                    document.getElementById('agentId').textContent = data.hash;
                    document.getElementById('createdAt').textContent = data.created_at;
                    document.getElementById('agentStatus').textContent = data.status;
                    document.getElementById('agentStatus').className = 'status-badge ' + data.status;
                    document.getElementById('channels').textContent = 
                        data.channels.map(c => c.name).join(', ') || '无';
                })
                .catch(e => console.error(e));
        }
    </script>
</body>
</html>
"""


@router.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """主页 - 根据域名返回不同页面"""
    host = request.headers.get("host", "")
    
    # 判断是否为 Agent 子域名（如 5178.feclaw.chat）
    agent_hash = extract_hash_from_host(host)
    
    if agent_hash:
        # Agent 子域名：返回 Agent 控制台
        return HOME_HTML
    else:
        # 主域名：返回介绍页
        return LANDING_HTML


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script src="/static/js/auth.js"></script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw 登录</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #0f0f23 0%, #1a1a2e 100%);
            color: #e0e0e0;
            min-height: 100vh;
            display: flex; align-items: center; justify-content: center;
        }
        .container { max-width: 500px; width: 100%; padding: 20px; }
        .card {
            background: #1a1a2e;
            border-radius: 16px;
            padding: 40px;
            border: 1px solid #2a2a4a;
        }
        .logo {
            text-align: center;
            margin-bottom: 30px;
        }
        .logo-icon {
            width: 60px; height: 60px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border-radius: 15px;
            display: inline-flex; align-items: center; justify-content: center;
            font-size: 30px;
            margin-bottom: 15px;
        }
        h1 { font-size: 24px; margin-bottom: 10px; text-align: center; }
        p { color: #888; margin-bottom: 25px; text-align: center; }
        .input-group { margin-bottom: 15px; }
        label { display: block; margin-bottom: 8px; color: #888; font-size: 14px; }
        input {
            width: 100%;
            padding: 12px 16px;
            background: #0f0f1a;
            border: 1px solid #2a2a4a;
            border-radius: 8px;
            color: #fff;
            font-size: 16px;
            text-align: center;
        }
        input:focus { outline: none; border-color: #667eea; }
        input::placeholder { color: #555; }
        button {
            width: 100%;
            padding: 14px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border: none;
            border-radius: 8px;
            color: white;
            font-size: 16px;
            cursor: pointer;
            transition: all 0.2s;
            margin-top: 10px;
        }
        button:hover { opacity: 0.9; }
        button:disabled { opacity: 0.5; cursor: not-allowed; }
        .back { display: block; text-align: center; margin-top: 20px; color: #667eea; text-decoration: none; }
        .error-msg { color: #ff6b6b; font-size: 14px; text-align: center; margin-top: 15px; }
        .hint { color: #666; font-size: 12px; text-align: center; margin-bottom: 20px; }
    </style>
</head>
<body>
    <div class="container">
        <div class="card">
            <div class="logo">
                <div class="logo-icon">🌊</div>
            </div>
            <h1>FeClaw 登录</h1>
            <p>请输入 Agent 发送给您的登录码</p>
            <div class="hint">Agent Hash 从域名自动识别，只需输入验证码</div>
            <div class="input-group">
                <label>Agent Hash (自动识别)</label>
                <input type="text" id="agentHashInput" placeholder="abcd" maxlength="4" readonly>
            </div>
            <div class="input-group">
                <label>6 位验证码</label>
                <input type="text" id="totpInput" placeholder="000000" maxlength="6" autocomplete="off">
            </div>
            <button onclick="verify()" id="loginBtn">验证并登录</button>
            <a href="/" class="back">← 返回主页</a>
            <div class="error-msg" id="errorMsg"></div>
        </div>
    </div>
    <script>
        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        const urlParams = new URLSearchParams(window.location.search);
        const totpParam = urlParams.get('totp');
        const redirectParam = urlParams.get('redirect') || '/chat/';

        // 显示 Agent Hash
        if (agentHash) {
            document.getElementById('agentHashInput').value = agentHash;
        }

        // 如果 URL 中有 TOTP 参数，自动填入
        if (totpParam) {
            document.getElementById('totpInput').value = totpParam;
            // 自动验证
            setTimeout(() => verify(), 500);
        }

        async function verify() {
            const code = document.getElementById('totpInput').value;
            const errorMsg = document.getElementById('errorMsg');
            const loginBtn = document.getElementById('loginBtn');

            if (code.length !== 6) {
                errorMsg.textContent = '请输入 6 位验证码';
                return;
            }

            if (!agentHash) {
                errorMsg.textContent = '无法识别 Agent Hash，请使用正确的域名访问';
                return;
            }

            errorMsg.textContent = '';
            loginBtn.disabled = true;
            loginBtn.textContent = '验证中...';

            try {
                const res = await fetch('/api/totp/verify', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ agent_hash: agentHash, code: code })
                });

                if (res.ok) {
                    const data = await res.json();
                    // 使用 Auth.setAuth 存储认证信息
                    Auth.setAuth(data.token, data.expires_at, { agent_hash: data.agent_hash });
                    window.location.href = redirectParam;
                } else {
                    const err = await res.json();
                    errorMsg.textContent = '验证失败: ' + (err.detail || '未知错误');
                    loginBtn.disabled = false;
                    loginBtn.textContent = '验证并登录';
                }
            } catch (e) {
                errorMsg.textContent = '请求失败: ' + e.message;
                loginBtn.disabled = false;
                loginBtn.textContent = '验证并登录';
            }
        }

        document.getElementById('totpInput').addEventListener('keypress', e => {
            if (e.key === 'Enter') verify();
        });

        // 自动聚焦验证码输入框
        document.getElementById('totpInput').focus();
    </script>
</body>
</html>
"""


INITIALIZE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script src="/static/js/auth.js"></script>
    <script>
        // 阻塞式检查认证，未认证则不渲染页面
        Auth.checkAuthBeforeRender().then(authenticated => {
            if (!authenticated) {
                // 阻止页面渲染
                document.write('<div style="display:none">');
            }
        });
    </script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw - 初始化</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #0f0f23 0%, #1a1a2e 100%);
            color: #e0e0e0;
            min-height: 100vh;
            display: flex; align-items: center; justify-content: center;
        }
        .container { max-width: 500px; width: 100%; padding: 20px; }
        .card {
            background: #1a1a2e;
            border-radius: 16px;
            padding: 40px;
            border: 1px solid #2a2a4a;
        }
        h1 { font-size: 24px; margin-bottom: 10px; text-align: center; }
        p { color: #888; margin-bottom: 30px; text-align: center; }
        .input-group { margin-bottom: 20px; }
        label { display: block; margin-bottom: 8px; color: #888; font-size: 14px; }
        input {
            width: 100%;
            padding: 12px 16px;
            background: #0f0f1a;
            border: 1px solid #2a2a4a;
            border-radius: 8px;
            color: #fff;
            font-size: 16px;
        }
        input:focus { outline: none; border-color: #667eea; }
        button {
            width: 100%;
            padding: 14px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border: none;
            border-radius: 8px;
            color: white;
            font-size: 16px;
            cursor: pointer;
            transition: all 0.2s;
        }
        button:hover { opacity: 0.9; }
        .back { display: block; text-align: center; margin-top: 20px; color: #667eea; text-decoration: none; }
    </style>
</head>
<body>
    <div class="container">
        <div class="card">
            <h1>🔐 验证身份</h1>
            <p>请输入 Agent 发送给您的登录码</p>
            <div class="input-group">
                <label>6 位验证码</label>
                <input type="text" id="totpInput" placeholder="000000" maxlength="6" autocomplete="off">
            </div>
            <button onclick="verify()">验证并登录</button>
            <a href="/" class="back">← 返回主页</a>
        </div>
    </div>
    <script>
        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        const urlParams = new URLSearchParams(window.location.search);
        const totpParam = urlParams.get('totp');
        
        if (totpParam) {
            document.getElementById('totpInput').value = totpParam;
        }
        
        async function verify() {
            const code = document.getElementById('totpInput').value;
            if (code.length !== 6) {
                alert('请输入 6 位验证码');
                return;
            }
            
            try {
                const res = await fetch('/api/totp/verify', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ agent_hash: agentHash, code: code })
                });
                
                if (res.ok) {
                    const data = await res.json();
                    // 使用 Auth.setAuth 存储认证信息
                    Auth.setAuth(data.token, data.expires_at, { agent_hash: data.agent_hash });
                    window.location.href = '/';
                } else {
                    const err = await res.json();
                    alert('验证失败: ' + (err.detail || '未知错误'));
                }
            } catch (e) {
                alert('请求失败: ' + e.message);
            }
        }
        
        document.getElementById('totpInput').addEventListener('keypress', e => {
            if (e.key === 'Enter') verify();
        });
    </script>
</body>
</html>
"""


@router.get("/login", response_class=HTMLResponse)
async def login_page():
    """登录页面"""
    return LOGIN_HTML


# ==================== Agent 初始化 API ====================

class InitializeRequest(BaseModel):
    persona: str
    name: Optional[str] = ""
    description: Optional[str] = ""


@router.get("/api/agent/status")
async def get_agent_status_api(request: Request):
    """获取 Agent 状态"""
    agent_hash = extract_hash_from_host(request.headers.get("host", ""))
    if not agent_hash:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid agent hash")
    
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Agent not found")
        
        from services.agent_init_service import agent_init_service
        status = agent_init_service.get_agent_status(db, agent)
        
        return {
            "agent_hash": agent_hash,
            "name": agent.name,
            "description": agent.description,
            "status": agent.status,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None,
            "profile_files": status.get("profile_files", {}),
            "vfs_directories": status.get("vfs_directories", [])
        }
    finally:
        db.close()


@router.post("/api/agent/initialize")
async def initialize_agent_api(request: Request, body: InitializeRequest):
    """初始化 Agent"""
    agent_hash = extract_hash_from_host(request.headers.get("host", ""))
    if not agent_hash:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid agent hash")
    
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Agent not found")
        
        if agent.status == "initialized":
            from fastapi import HTTPException
            raise HTTPException(status_code=400, detail="Agent already initialized")
        
        from services.agent_init_service import agent_init_service
        
        # 更新 Agent 名称和描述
        if body.name:
            agent.name = body.name
        if body.description:
            agent.description = body.description
        
        # 初始化 Agent（创建 persona、tools.json、config.json、VFS 目录）
        result = agent_init_service.initialize_agent(
            db=db,
            agent=agent,
            persona=body.persona
        )
        
        return {
            "status": "success",
            "message": f"Agent {agent_hash} initialized successfully",
            "result": result
        }
    finally:
        db.close()


INITIALIZE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>初始化 Agent</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #0f0f23 0%, #1a1a2e 100%);
            color: #e0e0e0;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }
        .container {
            background: rgba(255,255,255,0.05);
            border-radius: 16px;
            padding: 40px;
            width: 100%;
            max-width: 700px;
            box-shadow: 0 8px 32px rgba(0,0,0,0.3);
        }
        h1 {
            font-size: 28px;
            margin-bottom: 8px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }
        .subtitle {
            color: #888;
            margin-bottom: 30px;
            font-size: 14px;
        }
        .form-group {
            margin-bottom: 24px;
        }
        label {
            display: block;
            margin-bottom: 8px;
            font-weight: 500;
            color: #ccc;
        }
        input[type="text"], textarea {
            width: 100%;
            padding: 12px 16px;
            background: rgba(255,255,255,0.05);
            border: 1px solid rgba(255,255,255,0.1);
            border-radius: 8px;
            color: #fff;
            font-size: 14px;
            transition: border-color 0.2s;
        }
        input[type="text"]:focus, textarea:focus {
            outline: none;
            border-color: #667eea;
        }
        textarea {
            min-height: 300px;
            font-family: 'Monaco', 'Menlo', monospace;
            font-size: 13px;
            line-height: 1.6;
            resize: vertical;
        }
        .hint {
            font-size: 12px;
            color: #666;
            margin-top: 8px;
        }
        .btn {
            width: 100%;
            padding: 14px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border: none;
            border-radius: 8px;
            color: white;
            font-size: 16px;
            font-weight: 500;
            cursor: pointer;
            transition: transform 0.2s, box-shadow 0.2s;
        }
        .btn:hover {
            transform: translateY(-2px);
            box-shadow: 0 4px 12px rgba(102,126,234,0.4);
        }
        .btn:disabled {
            opacity: 0.6;
            cursor: not-allowed;
            transform: none;
        }
        .error {
            color: #e74c3c;
            margin-top: 16px;
            padding: 12px;
            background: rgba(231,76,60,0.1);
            border-radius: 8px;
        }
        .success {
            color: #2ecc71;
            margin-top: 16px;
            padding: 12px;
            background: rgba(46,204,113,0.1);
            border-radius: 8px;
        }
        .loading {
            display: inline-block;
            width: 16px;
            height: 16px;
            border: 2px solid #fff;
            border-radius: 50%;
            border-top-color: transparent;
            animation: spin 1s linear infinite;
            margin-right: 8px;
        }
        @keyframes spin {
            to { transform: rotate(360deg); }
        }
    </style>
</head>
<body>
    <div class="container">
        <h1>🚀 初始化 Agent</h1>
        <p class="subtitle" id="agentHash">Agent: loading...</p>
        
        <form id="initForm">
            <div class="form-group">
                <label for="name">Agent 名称</label>
                <input type="text" id="name" placeholder="给我的 Agent 起个名字">
                <p class="hint">可选，默认使用 Agent hash 作为名称</p>
            </div>
            
            <div class="form-group">
                <label for="description">描述</label>
                <input type="text" id="description" placeholder="一句话介绍这个 Agent">
                <p class="hint">可选，帮助你和他人了解这个 Agent 的用途</p>
            </div>
            
            <div class="form-group">
                <label for="persona">人格设定</label>
                <textarea id="persona" placeholder="定义 Agent 的行为、能力和风格..."></textarea>
                <p class="hint">使用 Markdown 格式，支持标题、列表、代码块等</p>
            </div>
            
            <button type="submit" class="btn" id="submitBtn">初始化 Agent</button>
        </form>
        
        <div id="message"></div>
    </div>
    
    <script>
        const hashElement = document.getElementById('agentHash');
        const form = document.getElementById('initForm');
        const message = document.getElementById('message');
        const submitBtn = document.getElementById('submitBtn');
        
        // 从域名提取 agent hash
        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        
        if (agentHash) {
            hashElement.textContent = `Agent: ${agentHash}`;
            checkStatus();
        } else {
            hashElement.textContent = '无法识别 Agent';
            submitBtn.disabled = true;
        }
        
        async function checkStatus() {
            try {
                const res = await fetch('/api/agent/status');
                if (res.ok) {
                    const data = await res.json();
                    if (data.status === 'initialized') {
                        message.innerHTML = '<div class="success">✅ Agent 已初始化，正在跳转到聊天页面...</div>';
                        setTimeout(() => {
                            window.location.href = '/chat';
                        }, 2000);
                    } else {
                        // 加载默认 persona
                        loadDefaultPersona();
                    }
                }
            } catch (e) {
                console.error('Status check failed:', e);
            }
        }
        
        async function loadDefaultPersona() {
            const defaultPersona = `# FeClaw 助手

我是一个智能助手，帮助你完成各种任务。

## 核心能力

1. **文件操作**: 读写 workspace 目录下的文件
2. **对话管理**: 支持多轮对话、上下文压缩、会话保存
3. **工具调用**: 支持文件读写、bash 命令、网页搜索等
4. **子Agent**: 可启动子 Agent 处理复杂任务

## 使用规范

- 文件操作限制在 workspace 目录内
- 重要信息应保存到 memory/ 目录
- 可以使用 create_share_link 分享文件

## 工作模式

- **learning**: 学习模式，适合信息收集和整理
- **code**: 编码模式，适合编程任务
`;
            document.getElementById('persona').value = defaultPersona;
        }
        
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            
            const name = document.getElementById('name').value.trim();
            const description = document.getElementById('description').value.trim();
            const persona = document.getElementById('persona').value.trim();
            
            if (!persona) {
                message.innerHTML = '<div class="error">请填写人格设定</div>';
                return;
            }
            
            submitBtn.disabled = true;
            submitBtn.innerHTML = '<span class="loading"></span>初始化中...';
            message.innerHTML = '';
            
            try {
                const res = await fetch('/api/agent/initialize', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name, description, persona })
                });
                
                const data = await res.json();
                
                if (res.ok) {
                    message.innerHTML = '<div class="success">✅ 初始化成功！正在跳转到聊天页面...</div>';
                    setTimeout(() => {
                        window.location.href = '/chat';
                    }, 2000);
                } else {
                    message.innerHTML = `<div class="error">❌ 初始化失败: ${data.detail || JSON.stringify(data)}</div>`;
                    submitBtn.disabled = false;
                    submitBtn.textContent = '初始化 Agent';
                }
            } catch (e) {
                message.innerHTML = `<div class="error">❌ 网络错误: ${e.message}</div>`;
                submitBtn.disabled = false;
                submitBtn.textContent = '初始化 Agent';
            }
        });
    </script>
</body>
</html>
"""


@router.get("/initialize", response_class=HTMLResponse)
async def initialize_page(request: Request):
    """初始化页面"""
    return INITIALIZE_HTML


FILES_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script src="/static/js/auth.js"></script>
    <script>
        // 阻塞式检查认证，未认证则不渲染页面
        Auth.checkAuthBeforeRender().then(authenticated => {
            if (!authenticated) {
                // 阻止页面渲染
                document.write('<div style="display:none">');
            }
        });
    </script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw 文件管理</title>
    <!-- highlight.js 语法高亮 -->
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css">
    <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
    <!-- COS SDK -->
    <script src="https://unpkg.com/cos-js-sdk-v5/dist/cos-js-sdk-v5.min.js"></script>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #f5f5f5; min-height: 100vh; }
        .header {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            padding: 15px 20px;
            display: flex; justify-content: space-between; align-items: center;
            color: white;
        }
        .header h1 { font-size: 18px; display: flex; align-items: center; gap: 10px; }
        .header .agent { color: #888; font-size: 14px; }
        .header button {
            padding: 8px 16px;
            background: rgba(255,255,255,0.1);
            color: white;
            border: 1px solid rgba(255,255,255,0.2);
            border-radius: 6px;
            cursor: pointer;
        }
        .breadcrumb { background: white; padding: 12px 20px; border-bottom: 1px solid #eee; }
        .breadcrumb a { color: #667eea; text-decoration: none; }
        .toolbar { padding: 15px 20px; display: flex; gap: 10px; }
        .toolbar button {
            padding: 8px 16px;
            border: 1px solid #ddd;
            background: white;
            border-radius: 6px;
            cursor: pointer;
        }
        .toolbar button.primary {
            background: #667eea;
            color: white;
            border-color: #667eea;
        }
        .file-list { background: white; margin: 0 20px 20px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
        .file-item {
            display: flex; align-items: center;
            padding: 12px 15px;
            border-bottom: 1px solid #eee;
            cursor: pointer;
            transition: background 0.2s;
        }
        .file-item:hover { background: #f8f8f8; }
        .file-item .icon { font-size: 20px; margin-right: 12px; }
        .file-item .name { flex: 1; }
        .file-item .size { color: #888; margin-right: 15px; font-size: 14px; }
        .file-item .actions { display: flex; gap: 8px; }
        .file-item .actions button { padding: 4px 8px; border: none; background: #f0f0f0; border-radius: 4px; cursor: pointer; }
        .file-item .actions button:hover { background: #e0e0e0; }
        .file-item .actions button.edit { color: #667eea; }
        .file-item .actions button.delete { color: #e74c3c; }
        .file-item .actions button.download { color: #27ae60; }
        .empty-state { text-align: center; padding: 60px 20px; color: #888; }
        .empty-state .icon { font-size: 48px; margin-bottom: 15px; }
        .back-link { display: inline-block; padding: 10px 20px; color: #667eea; text-decoration: none; }

        /* 编辑弹窗 */
        .modal { display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 1000; }
        .modal.active { display: flex; align-items: center; justify-content: center; }
        .modal-content { background: white; border-radius: 12px; width: 95%; max-width: 1000px; max-height: 85vh; overflow: hidden; display: flex; flex-direction: column; }
        .modal-header { padding: 15px 20px; border-bottom: 1px solid #eee; display: flex; justify-content: space-between; align-items: center; }
        .modal-header h2 { font-size: 18px; }
        .modal-header button { background: none; border: none; font-size: 24px; cursor: pointer; color: #888; }

        /* 编辑器容器 - 左右分栏 */
        .editor-container { flex: 1; display: flex; min-height: 400px; overflow: hidden; }
        .editor-pane { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
        .editor-pane-header { padding: 8px 15px; background: #f0f0f0; font-size: 12px; color: #666; border-bottom: 1px solid #ddd; }
        .editor-pane textarea { flex: 1; padding: 15px; border: none; font-family: 'Monaco', 'Consolas', 'Fira Code', monospace; font-size: 14px; resize: none; line-height: 1.5; }
        .editor-pane textarea:focus { outline: none; }

        /* 预览区域 */
        .preview-pane { flex: 1; border-left: 1px solid #ddd; display: flex; flex-direction: column; overflow: hidden; }
        .preview-pane pre { flex: 1; margin: 0; padding: 15px; overflow: auto; background: #1e1e1e; }
        .preview-pane code { font-family: 'Monaco', 'Consolas', 'Fira Code', monospace; font-size: 14px; line-height: 1.5; }

        /* 语法高亮模式切换 */
        .lang-selector { padding: 8px 15px; background: #f8f8f8; border-bottom: 1px solid #eee; }
        .lang-selector select { padding: 4px 8px; border: 1px solid #ddd; border-radius: 4px; font-size: 12px; }

        .modal-actions { padding: 15px 20px; border-top: 1px solid #eee; display: flex; justify-content: flex-end; gap: 10px; }
        .modal-actions button { padding: 8px 20px; border-radius: 6px; cursor: pointer; }
        .modal-actions .cancel { background: #f0f0f0; border: none; }
        .modal-actions .save { background: #667eea; color: white; border: none; }

        /* 上传进度 */
        .upload-progress { padding: 10px 20px; background: #e8f5e9; border-radius: 6px; margin: 10px 20px; }
        .upload-progress.error { background: #ffebee; }

        /* 移动端适配 */
        @media (max-width: 768px) {
            .editor-container { flex-direction: column; }
            .preview-pane { border-left: none; border-top: 1px solid #ddd; }
        }
    </style>
</head>
<body>
    <div class="header">
        <div>
            <h1>📁 FeClaw 文件管理</h1>
            <span class="agent" id="agentHash">加载中...</span>
        </div>
        <button onclick="logout()">🚪 退出</button>
    </div>
    <a href="/" class="back-link">← 返回主页</a>
    <div class="breadcrumb" id="breadcrumb"></div>
    <div class="toolbar">
        <button class="primary" onclick="newFile()">📝 新建</button>
        <button onclick="uploadFile()">📤 上传</button>
        <button onclick="loadFiles()">🔄 刷新</button>
        <input type="file" id="fileUploadInput" style="display: none;" onchange="handleFileUpload(event)">
    </div>
    <div class="upload-progress" id="uploadProgress" style="display: none;"></div>
    <div class="file-list" id="fileList">
        <div class="empty-state"><div class="icon">⏳</div><p>加载中...</p></div>
    </div>

    <!-- 编辑弹窗 -->
    <div class="modal" id="editModal">
        <div class="modal-content">
            <div class="modal-header">
                <h2 id="editFileName">编辑文件</h2>
                <button onclick="closeModal()">&times;</button>
            </div>
            <div class="lang-selector">
                <label>语法高亮: </label>
                <select id="langSelect" onchange="updateHighlight()">
                    <option value="auto">自动检测</option>
                    <option value="python">Python</option>
                    <option value="javascript">JavaScript</option>
                    <option value="typescript">TypeScript</option>
                    <option value="html">HTML</option>
                    <option value="css">CSS</option>
                    <option value="json">JSON</option>
                    <option value="yaml">YAML</option>
                    <option value="markdown">Markdown</option>
                    <option value="bash">Bash</option>
                    <option value="sql">SQL</option>
                    <option value="plaintext">无高亮</option>
                </select>
            </div>
            <div class="editor-container">
                <div class="editor-pane">
                    <div class="editor-pane-header">📝 编辑</div>
                    <textarea id="editContent" placeholder="文件内容..." oninput="updateHighlight()"></textarea>
                </div>
                <div class="preview-pane">
                    <div class="editor-pane-header">👁️ 预览</div>
                    <pre><code id="previewContent" class="hljs"></code></pre>
                </div>
            </div>
            <div class="modal-actions">
                <button class="cancel" onclick="closeModal()">取消</button>
                <button class="save" onclick="saveFile()">保存</button>
            </div>
        </div>
    </div>

    <script>
        let jwt = localStorage.getItem('feclaw_jwt');
        let currentPath = '';
        let editingFile = null;
        let cosClient = null;
        let stsCredential = null;
        let bucket = '';
        let region = '';
        let userPrefix = '';

        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        document.getElementById('agentHash').textContent = 'Agent: ' + agentHash;

        if (!jwt) {
            window.location.href = '/login';
        } else {
            initCosClient();
        }

        // 初始化 COS 客户端（获取 STS 凭证）
        async function initCosClient() {
            try {
                const res = await fetch('/api/file/sts-credential', {
                    headers: { 'Authorization': 'Bearer ' + jwt }
                });

                if (res.status === 401) {
                    logout();
                    return;
                }

                const data = await res.json();
                stsCredential = data.credentials;
                bucket = data.bucket;
                region = data.region;
                userPrefix = data.prefix;

                // 创建 COS SDK 客户端
                cosClient = new COS({
                    SecretId: stsCredential.secret_id,
                    SecretKey: stsCredential.secret_key,
                    XCosSecurityToken: stsCredential.session_token
                });

                console.log('[File] COS client initialized, prefix:', userPrefix);
                loadFiles();
            } catch (e) {
                console.error('[File] Failed to init COS client:', e);
                document.getElementById('fileList').innerHTML =
                    '<div class="empty-state"><div class="icon">❌</div><p>初始化失败: ' + e.message + '</p></div>';
            }
        }

        function logout() {
            localStorage.removeItem('feclaw_jwt');
            window.location.href = '/login';
        }

        // 使用 COS SDK 直接列出文件
        function loadFiles() {
            if (!cosClient) {
                document.getElementById('fileList').innerHTML =
                    '<div class="empty-state"><div class="icon">⏳</div><p>COS 客户端未初始化</p></div>';
                return;
            }

            const prefix = userPrefix + currentPath;
            const listPrefix = prefix.endsWith('/') ? prefix : prefix + '/';

            cosClient.getBucket({
                Bucket: bucket,
                Region: region,
                Prefix: listPrefix,
                MaxKeys: 1000
            }, function(err, data) {
                if (err) {
                    console.error('[File] List failed:', err);
                    document.getElementById('fileList').innerHTML =
                        '<div class="empty-state"><div class="icon">❌</div><p>加载失败: ' + err.message + '</p></div>';
                    return;
                }

                const objects = data.Contents || [];
                const files = parseCOSObjects(objects, listPrefix);
                renderFiles(files);
                updateBreadcrumb();
            });
        }

        // 解析 COS 返回的对象列表
        function parseCOSObjects(objects, prefix) {
            const files = [];
            const seenNames = new Set();

            for (const obj of objects) {
                const key = obj.Key;
                const relPath = key.substring(prefix.length);

                if (!relPath) continue;

                // 处理子目录（只取第一级）
                if (relPath.includes('/')) {
                    const dirName = relPath.split('/')[0];
                    if (dirName && !seenNames.has(dirName)) {
                        seenNames.add(dirName);
                        files.push({
                            name: dirName,
                            path: currentPath ? currentPath + '/' + dirName : dirName,
                            size: 0,
                            type: 'dir',
                            updated_at: ''
                        });
                    }
                } else {
                    if (!seenNames.has(relPath)) {
                        seenNames.add(relPath);
                        files.push({
                            name: relPath,
                            path: currentPath ? currentPath + '/' + relPath : relPath,
                            size: obj.Size || 0,
                            type: 'file',
                            updated_at: obj.LastModified || ''
                        });
                    }
                }
            }

            // 排序：目录在前，然后按名称排序
            files.sort((a, b) => {
                if (a.type === 'dir' && b.type !== 'dir') return -1;
                if (a.type !== 'dir' && b.type === 'dir') return 1;
                return a.name.localeCompare(b.name);
            });

            return files;
        }

        function renderFiles(files) {
            const list = document.getElementById('fileList');
            if (files.length === 0) {
                list.innerHTML = '<div class="empty-state"><div class="icon">📂</div><p>空文件夹</p></div>';
                return;
            }

            list.innerHTML = files.map(f => `
                <div class="file-item" onclick="${f.type === 'dir' ? `navigate('${f.path}')` : `openFile('${f.path}')`}">
                    <span class="icon">${f.type === 'dir' ? '📁' : '📄'}</span>
                    <span class="name">${f.name}</span>
                    <span class="size">${formatSize(f.size)}</span>
                    <div class="actions" onclick="event.stopPropagation()">
                        ${f.type !== 'dir' ? `<button class="download" onclick="downloadFile('${f.path}')">📥</button>` : ''}
                        ${f.type !== 'dir' ? `<button class="edit" onclick="openFile('${f.path}')">✏️</button>` : ''}
                        <button class="delete" onclick="deleteFile('${f.path}', '${f.name}')">🗑️</button>
                    </div>
                </div>
            `).join('');
        }

        function formatSize(bytes) {
            if (bytes === 0) return '-';
            const k = 1024;
            const sizes = ['B', 'KB', 'MB', 'GB'];
            const i = Math.floor(Math.log(bytes) / Math.log(k));
            return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
        }

        function updateBreadcrumb() {
            const bc = document.getElementById('breadcrumb');
            if (!currentPath) {
                bc.innerHTML = '<a href="/">📁 根目录</a>';
            } else {
                const parts = currentPath.split('/').filter(p => p);
                let html = '<a href="javascript:navigate(\'\\'\\')">📁 根目录</a>';
                let path = '';
                parts.forEach((part, i) => {
                    path += (path ? '/' : '') + part;
                    html += ' / <a href="javascript:navigate(\'' + path + '\\')">' + part + '</a>';
                });
                bc.innerHTML = html;
            }
        }

        function navigate(path) {
            currentPath = path;
            loadFiles();
        }

        // 使用签名 URL 下载文件内容
        async function openFile(path) {
            editingFile = path;
            document.getElementById('editFileName').textContent = path;
            document.getElementById('editContent').value = '加载中...';
            document.getElementById('editModal').classList.add('active');

            // 自动检测语言
            const lang = detectLanguage(path);
            document.getElementById('langSelect').value = lang;

            try {
                // 获取签名下载 URL
                const res = await fetch('/api/file/signed-url', {
                    method: 'POST',
                    headers: {
                        'Authorization': 'Bearer ' + jwt,
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ path: path, operation: 'download' })
                });

                if (res.ok) {
                    const data = await res.json();
                    // 直接 fetch 签名 URL
                    const contentRes = await fetch(data.url);
                    if (contentRes.ok) {
                        const content = await contentRes.text();
                        document.getElementById('editContent').value = content || '';
                        updateHighlight();
                    } else {
                        document.getElementById('editContent').value = '';
                        alert('文件不存在或无法读取');
                    }
                } else {
                    document.getElementById('editContent').value = '';
                    alert('获取签名 URL 失败');
                }
            } catch (e) {
                document.getElementById('editContent').value = '';
                alert('加载失败: ' + e.message);
            }
        }

        function detectLanguage(path) {
            const ext = path.split('.').pop().toLowerCase();
            const langMap = {
                'py': 'python',
                'js': 'javascript',
                'ts': 'typescript',
                'jsx': 'javascript',
                'tsx': 'typescript',
                'html': 'html',
                'htm': 'html',
                'css': 'css',
                'scss': 'css',
                'json': 'json',
                'yaml': 'yaml',
                'yml': 'yaml',
                'md': 'markdown',
                'sh': 'bash',
                'bash': 'bash',
                'sql': 'sql',
                'txt': 'plaintext'
            };
            return langMap[ext] || 'auto';
        }

        function updateHighlight() {
            const content = document.getElementById('editContent').value;
            const preview = document.getElementById('previewContent');
            const langSelect = document.getElementById('langSelect');
            const lang = langSelect.value;

            preview.textContent = content;
            preview.className = 'hljs language-' + (lang === 'auto' ? '' : lang);

            if (lang === 'auto') {
                hljs.highlightElement(preview);
            } else if (lang !== 'plaintext') {
                hljs.highlightElement(preview);
            }
        }

        function closeModal() {
            document.getElementById('editModal').classList.remove('active');
            editingFile = null;
        }

        // 使用签名 URL 上传保存文件
        async function saveFile() {
            if (!editingFile) return;

            const content = document.getElementById('editContent').value;

            try {
                // 获取签名上传 URL
                const res = await fetch('/api/file/signed-url', {
                    method: 'POST',
                    headers: {
                        'Authorization': 'Bearer ' + jwt,
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ path: editingFile, operation: 'upload' })
                });

                if (res.ok) {
                    const data = await res.json();
                    // 直接 PUT 到签名 URL
                    const uploadRes = await fetch(data.url, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'text/plain; charset=utf-8' },
                        body: content
                    });

                    if (uploadRes.ok) {
                        alert('保存成功');
                        closeModal();
                        loadFiles();
                    } else {
                        alert('上传失败: ' + uploadRes.status);
                    }
                } else {
                    const err = await res.json();
                    alert('获取签名 URL 失败: ' + (err.detail || '未知错误'));
                }
            } catch (e) {
                alert('保存失败: ' + e.message);
            }
        }

        function newFile() {
            const name = prompt('请输入文件名:');
            if (!name) return;

            const path = currentPath ? currentPath + '/' + name : name;
            editingFile = path;
            document.getElementById('editFileName').textContent = '新建: ' + name;
            document.getElementById('editContent').value = '';
            document.getElementById('editModal').classList.add('active');
        }

        // 上传文件（使用签名 URL）
        function uploadFile() {
            document.getElementById('fileUploadInput').click();
        }

        async function handleFileUpload(event) {
            const file = event.target.files[0];
            if (!file) return;

            const path = currentPath ? currentPath + '/' + file.name : file.name;
            const progressEl = document.getElementById('uploadProgress');
            progressEl.style.display = 'block';
            progressEl.className = 'upload-progress';
            progressEl.textContent = '⏳ 正在上传 ' + file.name + '...';

            try {
                // 获取签名上传 URL
                const res = await fetch('/api/file/signed-url', {
                    method: 'POST',
                    headers: {
                        'Authorization': 'Bearer ' + jwt,
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ path: path, operation: 'upload' })
                });

                if (res.ok) {
                    const data = await res.json();
                    // 直接 PUT 到签名 URL
                    const uploadRes = await fetch(data.url, {
                        method: 'PUT',
                        headers: { 'Content-Type': file.type || 'application/octet-stream' },
                        body: file
                    });

                    if (uploadRes.ok) {
                        progressEl.textContent = '✅ 上传成功: ' + file.name;
                        loadFiles();
                    } else {
                        progressEl.className = 'upload-progress error';
                        progressEl.textContent = '❌ 上传失败: ' + uploadRes.status;
                    }
                } else {
                    progressEl.className = 'upload-progress error';
                    progressEl.textContent = '❌ 获取签名 URL 失败';
                }
            } catch (e) {
                progressEl.className = 'upload-progress error';
                progressEl.textContent = '❌ 上传失败: ' + e.message;
            }

            event.target.value = '';
            setTimeout(() => progressEl.style.display = 'none', 3000);
        }

        // 下载文件（使用签名 URL）
        async function downloadFile(path) {
            try {
                const res = await fetch('/api/file/signed-url', {
                    method: 'POST',
                    headers: {
                        'Authorization': 'Bearer ' + jwt,
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ path: path, operation: 'download', expires: 300 })
                });

                if (res.ok) {
                    const data = await res.json();
                    // 创建下载链接
                    const a = document.createElement('a');
                    a.href = data.url;
                    a.download = path.split('/').pop();
                    a.target = '_blank';
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                } else {
                    alert('获取下载链接失败');
                }
            } catch (e) {
                alert('下载失败: ' + e.message);
            }
        }

        // 使用 COS SDK 直接删除文件
        async function deleteFile(path, name) {
            if (!confirm('确定要删除 "' + name + '" 吗？')) return;

            const key = userPrefix + path;

            cosClient.deleteObject({
                Bucket: bucket,
                Region: region,
                Key: key
            }, function(err, data) {
                if (err) {
                    alert('删除失败: ' + err.message);
                } else {
                    alert('删除成功');
                    loadFiles();
                }
            });
        }
    </script>
</body>
</html>
"""


@router.get("/files/", response_class=HTMLResponse)
@router.get("/files/{path:path}", response_class=HTMLResponse)
async def files(path: str = ""):
    """文件管理器"""
    return FILES_HTML


# ==================== 配置管理 API ====================

@router.get("/api/settings")
async def get_settings_api(request: Request, authorization: Optional[str] = Header(None)):
    """获取所有配置"""
    agent_hash = extract_hash_from_host(request.headers.get("host", ""))
    if not agent_hash:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    from services.agent_tools_service import AgentToolsService
    service = AgentToolsService(agent_hash)

    # 获取全局配置
    global_config = service.get_effective_config()

    # 获取 Web 渠道配置
    web_config = service.get_effective_config("web")

    # 获取微信渠道配置
    wechat_config = service.get_effective_config("wechat")

    return {
        "global": global_config,
        "web": web_config,
        "wechat": wechat_config
    }


class SettingsUpdateRequest(BaseModel):
    key: str
    value: str
    channel: Optional[str] = None  # None 表示全局配置


@router.put("/api/settings")
async def update_settings_api(request: Request, body: SettingsUpdateRequest, authorization: Optional[str] = Header(None)):
    """更新配置"""
    agent_hash = extract_hash_from_host(request.headers.get("host", ""))
    if not agent_hash:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    from services.agent_tools_service import AgentToolsService
    service = AgentToolsService(agent_hash)

    result = service.set_config(body.key, body.value, body.channel)

    if result.startswith("Error"):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=result)

    return {"status": "success", "message": result}


SETTINGS_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script src="/static/js/auth.js"></script>
    <script>
        // 阻塞式检查认证，未认证则不渲染页面
        Auth.checkAuthBeforeRender().then(authenticated => {
            if (!authenticated) {
                // 阻止页面渲染
                document.write('<div style="display:none">');
            }
        });
    </script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FeClaw 配置管理</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: #0f0f23;
            color: #e0e0e0;
            min-height: 100vh;
        }
        .header {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            padding: 15px 30px;
            display: flex; justify-content: space-between; align-items: center;
            border-bottom: 1px solid #2a2a4a;
        }
        .header h1 { font-size: 18px; color: #fff; }
        .header .agent { color: #888; font-size: 14px; }
        .header button {
            padding: 8px 16px;
            background: rgba(255,255,255,0.1);
            color: white;
            border: 1px solid rgba(255,255,255,0.2);
            border-radius: 6px;
            cursor: pointer;
        }
        .container { max-width: 1200px; margin: 0 auto; padding: 30px; }

        .config-section {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
            border-radius: 16px; padding: 25px; margin-bottom: 20px;
            border: 1px solid #2a2a4a;
        }
        .config-section h3 {
            font-size: 16px; margin-bottom: 20px;
            display: flex; align-items: center; gap: 10px;
            color: #fff;
        }

        .config-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 20px; }
        .config-item {
            background: #0f0f1a; padding: 15px; border-radius: 10px;
            display: flex; justify-content: space-between; align-items: center;
        }
        .config-item label { font-size: 14px; color: #888; }
        .config-item .value-display { font-size: 14px; color: #667eea; margin-left: 10px; }

        .config-input { display: flex; align-items: center; gap: 10px; }
        .config-input input[type="text"],
        .config-input input[type="number"] {
            padding: 8px 12px;
            background: #0f0f1a;
            border: 1px solid #2a2a4a;
            border-radius: 6px;
            color: #fff;
            width: 100px;
        }
        .config-input input:focus { outline: none; border-color: #667eea; }
        .config-input select {
            padding: 8px 12px;
            background: #0f0f1a;
            border: 1px solid #2a2a4a;
            border-radius: 6px;
            color: #fff;
        }

        .toggle-switch {
            position: relative; width: 50px; height: 26px;
        }
        .toggle-switch input {
            opacity: 0; width: 0; height: 0;
        }
        .toggle-slider {
            position: absolute; cursor: pointer;
            top: 0; left: 0; right: 0; bottom: 0;
            background-color: #2a2a4a;
            transition: 0.3s; border-radius: 26px;
        }
        .toggle-slider:before {
            position: absolute; content: "";
            height: 20px; width: 20px; left: 3px; bottom: 3px;
            background-color: #888; transition: 0.3s; border-radius: 50%;
        }
        .toggle-switch input:checked + .toggle-slider { background-color: #667eea; }
        .toggle-switch input:checked + .toggle-slider:before {
            transform: translateX(24px); background-color: #fff;
        }

        .channel-tabs { display: flex; gap: 10px; margin-bottom: 20px; }
        .channel-tab {
            padding: 8px 20px;
            background: #0f0f1a; border: 1px solid #2a2a4a;
            border-radius: 6px; cursor: pointer;
            transition: all 0.2s;
        }
        .channel-tab.active {
            background: #667eea; border-color: #667eea; color: #fff;
        }

        .save-bar {
            position: fixed; bottom: 0; left: 0; right: 0;
            background: #1a1a2e; padding: 15px 30px;
            border-top: 1px solid #2a2a4a;
            display: flex; justify-content: center; gap: 20px;
        }
        .save-btn {
            padding: 12px 30px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white; border: none;
            border-radius: 8px; cursor: pointer;
            font-size: 16px;
        }
        .save-btn:hover { opacity: 0.9; }
        .save-btn:disabled { opacity: 0.5; cursor: not-allowed; }

        .toast {
            position: fixed; top: 20px; right: 20px;
            padding: 15px 25px;
            background: #27ae60; color: white;
            border-radius: 8px;
            opacity: 0; transform: translateY(-20px);
            transition: all 0.3s;
        }
        .toast.show { opacity: 1; transform: translateY(0); }
        .toast.error { background: #e74c3c; }

        .back-link { display: inline-block; padding: 10px 30px; color: #667eea; text-decoration: none; }
    </style>
</head>
<body>
    <div class="header">
        <div>
            <h1>⚙️ 配置管理</h1>
            <span class="agent" id="agentHash">加载中...</span>
        </div>
        <button onclick="logout()">🚪 退出</button>
    </div>
    <a href="/" class="back-link">← 返回主页</a>
    <div class="container">
        <!-- 全局配置区 -->
        <div class="config-section">
            <h3>🌍 全局配置</h3>
            <div class="config-grid">
                <div class="config-item">
                    <label>心跳间隔 (秒)</label>
                    <div class="config-input">
                        <input type="number" id="heartbeat_interval" value="900" min="60" max="3600">
                    </div>
                </div>
                <div class="config-item">
                    <label>自动加载会话</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="session_auto_load" checked>
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
                <div class="config-item">
                    <label>摘要触发消息数</label>
                    <div class="config-input">
                        <input type="number" id="session_summary_trigger_count" value="50" min="10" max="500">
                    </div>
                </div>
            </div>
        </div>

        <!-- 渠道配置区 -->
        <div class="config-section">
            <h3>📱 渠道配置</h3>
            <div class="channel-tabs">
                <div class="channel-tab active" data-channel="web" onclick="switchChannel('web')">🌐 Web</div>
                <div class="channel-tab" data-channel="wechat" onclick="switchChannel('wechat')">💬 微信</div>
            </div>

            <!-- Web 渠道配置 -->
            <div id="web-config" class="config-grid">
                <div class="config-item">
                    <label>流式输出</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="web_streaming" checked>
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
                <div class="config-item">
                    <label>显示工具调用</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="web_show_tool_calls">
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
                <div class="config-item">
                    <label>深度思考</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="web_deep_thinking">
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
            </div>

            <!-- 微信渠道配置 -->
            <div id="wechat-config" class="config-grid" style="display: none;">
                <div class="config-item">
                    <label>流式输出</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="wechat_streaming" disabled>
                            <span class="toggle-slider"></span>
                        </label>
                        <span style="color: #888; font-size: 12px;">(微信不支持)</span>
                    </div>
                </div>
                <div class="config-item">
                    <label>显示工具调用</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="wechat_show_tool_calls">
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
                <div class="config-item">
                    <label>深度思考</label>
                    <div class="config-input">
                        <label class="toggle-switch">
                            <input type="checkbox" id="wechat_deep_thinking">
                            <span class="toggle-slider"></span>
                        </label>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- 保存按钮 -->
    <div class="save-bar">
        <button class="save-btn" onclick="saveAll()" id="saveBtn">💾 保存所有配置</button>
    </div>

    <!-- Toast 提示 -->
    <div class="toast" id="toast"></div>

    <script>
        let jwt = localStorage.getItem('feclaw_jwt');
        let currentChannel = 'web';
        let originalValues = {};

        const host = window.location.host;
        const hashMatch = host.match(/^([a-f0-9]{4})\./);
        const agentHash = hashMatch ? hashMatch[1] : null;
        document.getElementById('agentHash').textContent = 'Agent: ' + agentHash;

        if (!jwt) {
            window.location.href = '/login';
        } else {
            loadSettings();
        }

        function logout() {
            localStorage.removeItem('feclaw_jwt');
            window.location.href = '/login';
        }

        async function loadSettings() {
            try {
                const res = await fetch('/api/settings', {
                    headers: { 'Authorization': 'Bearer ' + jwt }
                });

                if (res.status === 401) {
                    logout();
                    return;
                }

                const data = await res.json();
                applySettings(data);
                saveOriginalValues();
            } catch (e) {
                showToast('加载配置失败: ' + e.message, true);
            }
        }

        function applySettings(data) {
            // 全局配置
            document.getElementById('heartbeat_interval').value = data.global['heartbeat.interval'] || 900;
            document.getElementById('session_auto_load').checked = data.global['session.auto_load'] !== false;
            document.getElementById('session_summary_trigger_count').value = data.global['session.summary_trigger_count'] || 50;

            // Web 渠道配置
            document.getElementById('web_streaming').checked = data.web['streaming'] !== false;
            document.getElementById('web_show_tool_calls').checked = data.web['show_tool_calls'] === true;
            document.getElementById('web_deep_thinking').checked = data.web['deep_thinking'] === true;

            // 微信渠道配置（流式输出强制关闭）
            document.getElementById('wechat_streaming').checked = false;
            document.getElementById('wechat_show_tool_calls').checked = data.wechat['show_tool_calls'] === true;
            document.getElementById('wechat_deep_thinking').checked = data.wechat['deep_thinking'] === true;
        }

        function saveOriginalValues() {
            originalValues = {
                'heartbeat.interval': document.getElementById('heartbeat_interval').value,
                'session.auto_load': document.getElementById('session_auto_load').checked,
                'session.summary_trigger_count': document.getElementById('session_summary_trigger_count').value,
                'web.streaming': document.getElementById('web_streaming').checked,
                'web.show_tool_calls': document.getElementById('web_show_tool_calls').checked,
                'web.deep_thinking': document.getElementById('web_deep_thinking').checked,
                'wechat.show_tool_calls': document.getElementById('wechat_show_tool_calls').checked,
                'wechat.deep_thinking': document.getElementById('wechat_deep_thinking').checked
            };
        }

        function switchChannel(channel) {
            currentChannel = channel;
            document.querySelectorAll('.channel-tab').forEach(tab => {
                tab.classList.toggle('active', tab.dataset.channel === channel);
            });
            document.getElementById('web-config').style.display = channel === 'web' ? 'grid' : 'none';
            document.getElementById('wechat-config').style.display = channel === 'wechat' ? 'grid' : 'none';
        }

        async function saveAll() {
            const saveBtn = document.getElementById('saveBtn');
            saveBtn.disabled = true;
            saveBtn.textContent = '保存中...';

            const updates = [
                // 全局配置
                { key: 'heartbeat.interval', value: document.getElementById('heartbeat_interval').value },
                { key: 'session.auto_load', value: document.getElementById('session_auto_load').checked.toString() },
                { key: 'session.summary_trigger_count', value: document.getElementById('session_summary_trigger_count').value },
                // Web 渠道配置
                { key: 'streaming', value: document.getElementById('web_streaming').checked.toString(), channel: 'web' },
                { key: 'show_tool_calls', value: document.getElementById('web_show_tool_calls').checked.toString(), channel: 'web' },
                { key: 'deep_thinking', value: document.getElementById('web_deep_thinking').checked.toString(), channel: 'web' },
                // 微信渠道配置（流式输出强制关闭）
                { key: 'streaming', value: 'false', channel: 'wechat' },
                { key: 'show_tool_calls', value: document.getElementById('wechat_show_tool_calls').checked.toString(), channel: 'wechat' },
                { key: 'deep_thinking', value: document.getElementById('wechat_deep_thinking').checked.toString(), channel: 'wechat' }
            ];

            let errors = [];
            for (const update of updates) {
                try {
                    const res = await fetch('/api/settings', {
                        method: 'PUT',
                        headers: {
                            'Authorization': 'Bearer ' + jwt,
                            'Content-Type': 'application/json'
                        },
                        body: JSON.stringify(update)
                    });

                    if (!res.ok) {
                        const err = await res.json();
                        errors.push(err.detail || '未知错误');
                    }
                } catch (e) {
                    errors.push(e.message);
                }
            }

            saveBtn.disabled = false;
            saveBtn.textContent = '💾 保存所有配置';

            if (errors.length > 0) {
                showToast('部分配置保存失败', true);
            } else {
                showToast('配置已保存');
                saveOriginalValues();
            }
        }

        function showToast(message, isError = false) {
            const toast = document.getElementById('toast');
            toast.textContent = message;
            toast.className = 'toast ' + (isError ? 'error' : '');
            toast.classList.add('show');
            setTimeout(() => toast.classList.remove('show'), 3000);
        }
    </script>
</body>
</html>
"""


@router.get("/settings", response_class=HTMLResponse)
async def settings_page():
    """配置管理页面"""
    return SETTINGS_HTML
