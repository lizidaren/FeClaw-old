"""
OAuth 和 Agent JWT 测试文件
"""

import sys
sys.path.insert(0, '.')

from services.oauth_service import oauth_service
from services.agent_jwt_service import agent_jwt_service


def test_oauth_service():
    """测试 OAuth 服务"""
    print("=" * 50)
    print("Testing OAuth Service")
    print("=" * 50)

    # 测试生成授权 URL
    state = "test_state_123"
    authorize_url = oauth_service.get_authorize_url(state)
    print(f"Authorize URL: {authorize_url}")
    assert "client_id=feclaw" in authorize_url
    assert "state=test_state_123" in authorize_url
    print("✓ Generate authorize URL: PASSED")

    # 测试配置
    print(f"Provider URL: {oauth_service.provider_url}")
    print(f"Client ID: {oauth_service.client_id}")
    print(f"Redirect URI: {oauth_service.redirect_uri}")
    print("✓ OAuth configuration: PASSED")


def test_agent_jwt_service():
    """测试 Agent JWT 服务"""
    print("\n" + "=" * 50)
    print("Testing Agent JWT Service")
    print("=" * 50)

    # 测试签发 JWT
    user_id = 1
    agent_id = 100
    agent_hash = "a1b2"
    permissions = ["chat", "upload", "session"]

    token = agent_jwt_service.issue_agent_jwt(
        user_id=user_id,
        agent_id=agent_id,
        agent_hash=agent_hash,
        permissions=permissions,
        expire_hours=1
    )
    print(f"Issued Token: {token[:50]}...")
    print("✓ Issue Agent JWT: PASSED")

    # 测试验证 JWT
    payload = agent_jwt_service.verify_agent_jwt(token)
    assert payload is not None
    assert payload["user_id"] == user_id
    assert payload["agent_id"] == agent_id
    assert payload["agent_hash"] == agent_hash
    assert "chat" in payload["permissions"]
    print(f"Token Payload: {payload}")
    print("✓ Verify Agent JWT: PASSED")

    # 测试刷新 JWT
    new_token = agent_jwt_service.refresh_agent_jwt(token)
    assert new_token is not None
    print(f"Refreshed Token: {new_token[:50]}...")
    print("✓ Refresh Agent JWT: PASSED")

    # 测试权限检查
    has_chat_permission = agent_jwt_service.check_permission(token, "chat")
    has_admin_permission = agent_jwt_service.check_permission(token, "admin")
    print(f"Has 'chat' permission: {has_chat_permission}")
    print(f"Has 'admin' permission: {has_admin_permission}")
    assert has_chat_permission is True
    assert has_admin_permission is False
    print("✓ Check permission: PASSED")

    # 测试无效 token
    invalid_payload = agent_jwt_service.verify_agent_jwt("invalid_token")
    assert invalid_payload is None
    print("✓ Reject invalid token: PASSED")


def test_oauth_jwt_creation():
    """测试 OAuth 本地 JWT 创建"""
    print("\n" + "=" * 50)
    print("Testing OAuth Local JWT Creation")
    print("=" * 50)

    user_info = {
        "sub": "platform_user_123",
        "username": "testuser",
        "email": "test@example.com"
    }

    local_jwt = oauth_service.create_local_jwt(user_info)
    print(f"Local JWT: {local_jwt[:50]}...")
    print("✓ Create local JWT: PASSED")


if __name__ == "__main__":
    test_oauth_service()
    test_agent_jwt_service()
    test_oauth_jwt_creation()

    print("\n" + "=" * 50)
    print("All tests passed!")
    print("=" * 50)