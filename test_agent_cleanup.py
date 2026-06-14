"""
测试 Agent 删除清理功能
"""
import os
import sys
import tempfile
import shutil

# 添加项目路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models.database import SessionLocal, AgentProfile, User, ConversationSession, ChatHistory, WeChatBinding
from services.agent_cleanup_service import agent_cleanup_service
from services.agent_init_service import agent_init_service
from datetime import datetime


def test_agent_cleanup():
    """测试 Agent 清理功能"""
    db = SessionLocal()
    
    try:
        # 1. 创建测试用户（如果不存在）
        test_user = db.query(User).filter(User.username == "test_cleanup_user").first()
        if not test_user:
            test_user = User(
                username="test_cleanup_user",
                password_hash="test_hash",
                salt="test_salt",
                is_admin=False,
                created_at=datetime.utcnow()
            )
            db.add(test_user)
            db.commit()
            db.refresh(test_user)
            print(f"✅ Created test user: id={test_user.id}")
        else:
            print(f"✅ Using existing test user: id={test_user.id}")
        
        # 2. 创建测试 Agent
        test_agent = agent_init_service.create_agent(
            db=db,
            user_id=test_user.id,
            name="Test Cleanup Agent",
            description="Agent for testing cleanup functionality"
        )
        print(f"✅ Created test agent: hash={test_agent.hash}, id={test_agent.id}")
        
        # 3. 初始化 Agent（创建配置文件）
        init_result = agent_init_service.initialize_agent(db, test_agent)
        print(f"✅ Initialized test agent: {init_result}")
        
        # 4. 创建一些测试数据
        # 4.1 创建对话会话
        test_session = ConversationSession(
            session_id=f"test_session_{test_agent.hash}",
            user_id=test_user.id,
            agent_hash=test_agent.hash,
            created_at=datetime.utcnow(),
            messages="[]",
            message_count=0
        )
        db.add(test_session)
        
        # 4.2 创建聊天历史
        test_history = ChatHistory(
            user_id=test_user.id,
            agent_hash=test_agent.hash,
            role="user",
            content="Test message",
            created_at=datetime.utcnow()
        )
        db.add(test_history)
        
        db.commit()
        print(f"✅ Created test data: session, chat_history")
        
        # 5. 验证测试数据存在
        sessions_before = db.query(ConversationSession).filter(
            ConversationSession.agent_hash == test_agent.hash
        ).count()
        history_before = db.query(ChatHistory).filter(
            ChatHistory.agent_hash == test_agent.hash
        ).count()
        print(f"📊 Before cleanup: {sessions_before} sessions, {history_before} chat records")
        
        # 6. 执行清理
        cleanup_result = agent_cleanup_service.cleanup_agent(db, test_agent)
        print(f"\n🧹 Cleanup results:")
        print(f"  - Database records: {cleanup_result['database_records']}")
        print(f"  - VFS files: {cleanup_result['vfs_files']}")
        print(f"  - Local files: {cleanup_result['local_files']}")
        if cleanup_result['errors']:
            print(f"  - Errors: {cleanup_result['errors']}")
        
        # 7. 删除 Agent 记录
        db.delete(test_agent)
        db.commit()
        print(f"✅ Deleted agent record")
        
        # 8. 验证数据已被清理
        sessions_after = db.query(ConversationSession).filter(
            ConversationSession.agent_hash == test_agent.hash
        ).count()
        history_after = db.query(ChatHistory).filter(
            ChatHistory.agent_hash == test_agent.hash
        ).count()
        agent_exists = db.query(AgentProfile).filter(
            AgentProfile.hash == test_agent.hash
        ).first()
        
        print(f"\n📊 After cleanup: {sessions_after} sessions, {history_after} chat records")
        
        # 9. 验证本地文件已被删除
        profile_dir = os.path.join(os.path.dirname(__file__), "agent_profiles", test_agent.hash)
        local_files_deleted = not os.path.exists(profile_dir)
        
        # 10. 测试结果
        print("\n" + "="*50)
        print("📋 Test Results:")
        print(f"  ✅ Sessions cleaned: {sessions_after == 0}")
        print(f"  ✅ Chat history cleaned: {history_after == 0}")
        print(f"  ✅ Agent record deleted: {agent_exists is None}")
        print(f"  ✅ Local files deleted: {local_files_deleted}")
        
        if (sessions_after == 0 and history_after == 0 and 
            agent_exists is None and local_files_deleted):
            print("\n🎉 All tests passed!")
        else:
            print("\n❌ Some tests failed!")
            
    except Exception as e:
        print(f"\n❌ Test failed with error: {str(e)}")
        import traceback
        traceback.print_exc()
        db.rollback()
    finally:
        # 清理测试用户
        try:
            test_user = db.query(User).filter(User.username == "test_cleanup_user").first()
            if test_user:
                db.delete(test_user)
                db.commit()
                print("\n🧹 Cleaned up test user")
        except:
            pass
        db.close()


if __name__ == "__main__":
    test_agent_cleanup()
