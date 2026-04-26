"""
Agent 初始化测试
测试 Agent 创建、初始化和 VFS 配置
"""

import os
import sys
import json

# 添加项目路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def test_agent_init_service():
    """测试 Agent 初始化服务"""
    print("\n=== 测试 AgentInitService ===")

    from services.agent_init_service import AgentInitService

    service = AgentInitService()

    # 测试 profile 目录
    profiles_dir = service.AGENT_PROFILES_DIR
    print(f"Agent profiles 目录: {profiles_dir}")
    assert os.path.exists(profiles_dir), "agent_profiles 目录不存在"
    print("✓ agent_profiles 目录存在")

    # 测试加载 Agent 5178 配置
    persona = service.load_agent_persona("5178")
    assert persona is not None, "Agent 5178 persona 不存在"
    print(f"✓ Agent 5178 persona 加载成功 (长度: {len(persona)} 字符)")

    tools = service.load_agent_tools("5178")
    assert tools is not None, "Agent 5178 tools 不存在"
    assert "enabled" in tools, "tools 配置缺少 enabled 字段"
    print(f"✓ Agent 5178 tools 加载成功 (启用工具: {len(tools['enabled'])} 个)")

    config = service.load_agent_config("5178")
    assert config is not None, "Agent 5178 config 不存在"
    assert config.get("llm_provider") == "deepseek", "config llm_provider 配置错误"
    print(f"✓ Agent 5178 config 加载成功 (provider: {config['llm_provider']})")

    return True


def test_vfs_agent_binding():
    """测试 VFS agent_id 绑定"""
    print("\n=== 测试 VFS Agent 绑定 ===")

    from services.virtual_filesystem import VirtualFileSystem

    # 测试用户模式
    vfs_user = VirtualFileSystem(user_id="test_user")
    print(f"用户模式 base_path: {vfs_user.base_path}")
    assert "user_workspaces" in vfs_user.base_path, "用户模式路径错误"
    assert "test_user" in vfs_user.base_path, "用户 ID 未包含在路径中"
    print("✓ 用户模式 VFS 初始化成功")

    # 测试 Agent 绑定模式
    vfs_agent = VirtualFileSystem(user_id="test_user", agent_id="5178")
    print(f"Agent 绑定模式 base_path: {vfs_agent.base_path}")
    assert "agents" in vfs_agent.base_path, "Agent 绑定模式路径错误"
    assert "5178" in vfs_agent.base_path, "Agent ID 未包含在路径中"
    print("✓ Agent 绑定模式 VFS 初始化成功")

    return True


def test_database_models():
    """测试数据库模型"""
    print("\n=== 测试数据库模型 ===")

    from models.database import Base, engine, AgentProfile
    from models.agent_profile import AgentProfile as AgentProfileModel

    # 检查表是否存在
    from sqlalchemy import inspect
    inspector = inspect(engine)
    tables = inspector.get_table_names()

    print(f"数据库表: {tables}")
    assert "agent_profiles" in tables, "agent_profiles 表不存在"
    print("✓ agent_profiles 表存在")

    return True


def test_console_routes():
    """测试控制台路由"""
    print("\n=== 测试控制台路由 ===")

    from routers.console import router

    routes = [route.path for route in router.routes]
    print(f"控制台路由: {routes}")

    # 检查新增的初始化路由
    init_routes = [
        "/api/console/agents/{agent_id}/initialize",
        "/api/console/agents/{agent_id}/status",
        "/api/console/agents/{agent_id}/persona",
        "/api/console/agents/{agent_id}/tools",
        "/api/console/agents/{agent_id}/config"
    ]

    for route in init_routes:
        assert route in routes, f"路由 {route} 不存在"
        print(f"✓ 路由 {route} 存在")

    return True


def test_app_import():
    """测试应用导入"""
    print("\n=== 测试应用导入 ===")

    try:
        from main import app
        print(f"应用名称: {app.title}")
        print(f"应用版本: {app.version}")
        print("✓ 应用导入成功")
        return True
    except Exception as e:
        print(f"✗ 应用导入失败: {e}")
        return False


def run_tests():
    """运行所有测试"""
    print("=" * 50)
    print("FeClaw Agent 初始化测试")
    print("=" * 50)

    tests = [
        ("AgentInitService", test_agent_init_service),
        ("VFS Agent 绑定", test_vfs_agent_binding),
        ("数据库模型", test_database_models),
        ("控制台路由", test_console_routes),
        ("应用导入", test_app_import),
    ]

    results = []
    for name, test_func in tests:
        try:
            result = test_func()
            results.append((name, result, None))
        except Exception as e:
            results.append((name, False, str(e)))

    # 打印结果摘要
    print("\n" + "=" * 50)
    print("测试结果摘要")
    print("=" * 50)

    passed = 0
    failed = 0
    for name, result, error in results:
        if result:
            print(f"✓ {name}: 通过")
            passed += 1
        else:
            print(f"✗ {name}: 失败 - {error}")
            failed += 1

    print(f"\n总计: {passed} 通过, {failed} 失败")

    return failed == 0


if __name__ == "__main__":
    success = run_tests()
    sys.exit(0 if success else 1)