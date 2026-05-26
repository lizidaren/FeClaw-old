# Agent 配置页 AI 助手重设计（修订版）

> 2026-05-26
> 核心原则：后端只做 LLM API 转发 + 联网搜索转发，工具逻辑全在前端

---

## 一、架构

```
┌─────────────────────────────────────────────────┐
│                  前端浏览器                        │
│                                                   │
│  用户输入 → 构建 messages[] → 发到后端              │
│       ↓                                           │
│  后端代理 DeepSeek (SSE 流式)                        │
│       ↓                                           │
│  流式解析: text / tool_call                         │
│       ↓                                           │
│  如果是 tool_call:                                 │
│    ├─ read_file    → 直接从 textarea 读取内容        │
│    ├─ edit_file    → 在 textarea 执行搜索替换        │
│    ├─ write_file   → 覆盖 textarea 全部内容          │
│    └─ web_search   → 调用后端代理 GET /api/search    │
│       ↓                                           │
│  将 tool_result 加入 messages[]                     │
│       ↓                                           │
│  继续发回后端 → 继续流式                             │
│       ↓                                           │
│  循环直到 LLM 返回纯文本                              │
│       ↓                                           │
│  显示最终回复气泡 + [应用更改] 按钮                    │
└─────────────────────────────────────────────────┘
```

**`edit_file` vs `write_file` 的区别：**

| 工具 | 操作 | 用户确认 |
|:----|:-----|:---------|
| `edit_file(file, old_string, new_string)` | textarea.value.replace(old, new) | 弹 [应用更改] 按钮 |
| `write_file(file, content)` | textarea.value = content | 弹 [应用更改] 按钮 |

两个工具都**不会自动应用**，LLM 只管建议，用户点按钮才生效。这样用户可以看到差异对比，再决定是否采用。

---

## 二、后端接口

### 1. `POST /api/agent/{hash}/chat` — LLM 代理

```json
// 请求
{
  "messages": [
    {"role": "system", "content": "你是配置助手..."},
    {"role": "user", "content": "优化我的 soul"}
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "read_file",
        "description": "读取配置文件内容",
        "parameters": {
          "type": "object",
          "properties": {
            "file": {"type": "string", "enum": ["soul.md", "identity.md", "user.md"]}
          },
          "required": ["file"]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "edit_file",
        "description": "替换式编辑文件",
        "parameters": {
          "type": "object",
          "properties": {
            "file": {"type": "string", "enum": ["soul.md", "identity.md", "user.md"]},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"}
          },
          "required": ["file", "old_string", "new_string"]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "write_file",
        "description": "完全覆盖写入文件",
        "parameters": {
          "type": "object",
          "properties": {
            "file": {"type": "string", "enum": ["soul.md", "identity.md", "user.md"]},
            "content": {"type": "string"}
          },
          "required": ["file", "content"]
        }
      }
    },
    {
      "type": "function",
      "function": {
        "name": "web_search",
        "description": "搜索互联网",
        "parameters": {
          "type": "object",
          "properties": {
            "query": {"type": "string"}
          },
          "required": ["query"]
        }
      }
    }
  ]
}

// SSE 响应（直接透传 DeepSeek 流）
data: {"choices":[{"delta":{"role":"assistant","content":"好的"}}]}
data: {"choices":[{"delta":{"content":"，我来看看"}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"read_file","arguments":"{\"file\":\"soul.md\"}"}}]}}]}
data: [DONE]
```

**后端只做：** 身份验证 → 透传 messages+tools 到 DeepSeek → 流式返回 SSE。什么都不处理。

### 2. `GET /api/agent/{hash}/search?q=xxx` — 联网搜索代理

```json
// 响应
{
  "results": [
    {"title": "...", "snippet": "...", "url": "..."}
  ]
}
```

---

## 三、前端设计

### 3.1 布局

**桌面端：左聊天右编辑（可拖拽调整宽度）**
**手机端：Tab 切换（聊天下方两个 Tab 按钮）**

```
┌──────────────────────────────────────┐
│  [💬 对话]  [📝 编辑]  ← Tab 按钮    │  ← 手机端
└──────────────────────────────────────┘
┌──── 当前 Tab ─────────────────────────┐
│  聊天 / 编辑...                       │
└──────────────────────────────────────┘


┌── AI 聊天 ──┬── 文件编辑 ──────────────┐
│             │  SOUL.md                 │  ← 桌面端
│ 气泡消息...   │  ┌─────────────────┐    │
│             │  │ textarea         │    │
│ [输入框]     │  └─────────────────┘    │
│             │  identity.md             │
│             │  user.md                 │
└─────────────┴──────────────────────────┘
```

### 3.2 工具执行流程（全前端）

```javascript
async function sendMessage(userText) {
    messages.push({role: "user", content: userText});
    
    while (true) {
        const response = await fetch("/api/agent/" + hash + "/chat", {
            method: "POST",
            body: JSON.stringify({messages, tools})
        });
        
        // 流式读取 SSE
        const reader = response.body.getReader();
        let fullContent = "";
        let toolCalls = [];
        
        while (true) {
            const {done, value} = await reader.read();
            if (done) break;
            // 解析 SSE 事件...
            // 如果是 tool_call delta → 拼装到 toolCalls[]
            // 如果是 text delta → 追加到 fullContent
        }
        
        // 如果有工具调用
        if (toolCalls.length > 0) {
            for (const tc of toolCalls) {
                const result = await executeTool(tc);
                messages.push({role: "assistant", tool_calls: [tc]});
                messages.push({role: "tool", content: result, tool_call_id: tc.id});
            }
            continue; // 继续循环发送给 LLM
        }
        
        // 纯文本回复 → 显示气泡 + [应用更改] 按钮
        messages.push({role: "assistant", content: fullContent});
        renderBubble(fullContent, suggestedEdits);
        break;
    }
}

async function executeTool(toolCall) {
    const {name, arguments: args} = toolCall.function;
    const parsed = JSON.parse(args);
    
    switch (name) {
        case "read_file":
            // 直接从 DOM 读取 textarea 内容
            return document.getElementById(inputMap[parsed.file]).value;
            
        case "edit_file":
            // 保存建议，不实际修改（等用户确认）
            suggestedEdits.push({file: parsed.file, 
                oldString: parsed.old_string, 
                newString: parsed.new_string});
            return "已记录编辑建议，等待用户确认";
            
        case "write_file":
            suggestedEdits.push({file: parsed.file, 
                oldString: null,  // 全量替换
                newString: parsed.content});
            return "已记录写入建议，等待用户确认";
            
        case "web_search":
            const res = await fetch("/api/agent/" + hash + "/search?q=" + 
                encodeURIComponent(parsed.query));
            const data = await res.json();
            return JSON.stringify(data.results.slice(0, 5));
    }
}
```

### 3.3 气泡消息渲染

```
┌──────────────────────────┐
│  🙋 你                   │
│  帮我优化 soul 的人格描述  │
└──────────────────────────┘

┌──────────────────────────┐
│  🤖 AI 助手              │
│  好的，我先看看当前内容...  │
│                          │
│  🔍 正在读取 soul.md...   │
│                          │
│  我建议你改成这样：        │
│  "你是一个温暖的导师..."   │
│                          │
│  ═══════════════════════  │
│  📝 修改建议              │
│  ├ soul.md: 替换式编辑    │
│  │ [应用更改] [查看差异]   │
│  └ user.md: 覆盖写入      │
│    [应用更改] [查看差异]   │
└──────────────────────────┘
```

### 3.4 [查看差异] 按钮

点击后在 textarea 中用高亮色块显示 old_string 位置，并显示替换预览（类似 GitHub diff）。

---

## 四、与现有可能的功能对比

| 功能 | 现在 | 重设计后 |
|:----|:----|:---------|
| AI 交互 | 单次生成，一问一答 | 多轮对话，有上下文 |
| 工具调用 | 无 | 4 个工具 (read/edit/write/search) |
| 修改生效 | 手动复制粘贴 | 点 [应用更改] 自动写入 |
| 后端职责 | 管全部逻辑 | 只代理 LLM + 搜索 |
| 移动端 | 无适配 | Tab 切换 |
| 状态管理 | 无 | 前端维护 messages[] |

---

## 五、实施路线

| 步骤 | 内容 | 难度 |
|:----|:-----|:----:|
| 1 | 后端精简：新建 chat 代理端点（透传 DeepSeek）+ 搜索代理端点 | ⭐ |
| 2 | 前端工具循环：SSE 解析 + tool_call 执行 + 重新发送 | ⭐⭐ |
| 3 | 前端 UI：左侧聊天面板 + 气泡渲染 + 流式显示 | ⭐⭐ |
| 4 | applyEdit：文本差异检测 + textarea 注入 + 对比 | ⭐⭐ |
| 5 | 移动端适配：Tab 切换 + 响应式 | ⭐ |
| 6 | [查看差异] diff 高亮 | ⭐⭐⭐ |
