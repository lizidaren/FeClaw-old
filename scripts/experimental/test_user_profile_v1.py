#!/usr/bin/env python3
"""
User Profile 画像提取 v1 — 基于教育学理论的 SubAgent 原型测试

用 DeepSeek V4 Flash 测试从对话中提取学习者画像信号。
聚焦：理论驱动 + 可操作信号 + 实用性验证。
"""

import json
import os
import sys
import httpx
from datetime import datetime

# ── 配置 ──
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
if not DEEPSEEK_API_KEY:
    api_key_file = os.path.expanduser("~/.secrets/deepseek")
    if os.path.exists(api_key_file):
        with open(api_key_file) as f:
            DEEPSEEK_API_KEY = f.read().strip()

DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"  # → V4 Flash


# ════════════════════════════════════════════════════════════
# 第一幕：理论工具箱
# ════════════════════════════════════════════════════════════

THEORY_KNOWLEDGE_BASE = r"""
# 教育心理学理论参考（供画像提取使用）

## 1. 布鲁姆认知分类（修订版）— Anderson & Krathwohl, 2001
将认知过程分为六个层次，从低到高：
- 记忆（Remember）: 识别、回忆事实/定义/步骤；提问特征： "什么是""叫什么""定义是"
- 理解（Understand）: 用自己的话解释、总结、比较；提问特征："为什么""解释一下""什么意思"
- 应用（Apply）: 在新情境中使用知识；行为特征：做练习、解题、举新例子
- 分析（Analyze）: 拆解结构、区分因果、比较异同；行为特征："比较""区别""分析""分类"
- 评价（Evaluate）: 判断价值、论证合理性；行为特征："哪个更好""对不对""是否合理"
- 创造（Create）: 设计、构建新方案；行为特征："设计""编一道""写一个方案"
注意：学生提问的措辞不一定反映其真实认知水平（如高三学生也可能问"什么是"来复习）

## 2. 最近发展区（ZPD）— Vygotsky, 1978
- 实际发展区：学生独立能完成的任务难度
- 最近发展区：在帮助下能完成的任务难度（教学重点）
- 潜在发展区：即使有帮助也无法完成的难度
信号：学生说"有点懂但不会用" → 可能处于 ZPD
学生说"完全不会" → 可能超出 ZPD，需要拆解基础
学生说"太简单了" → 低于实际发展区

## 3. 自我效能感（Self-Efficacy）— Bandura, 1997
四个信息来源：
① 掌握经验（Mastery Experience）: 过去成功/失败的经验 → 最强的来源
② 替代经验（Vicarious Experience）: 观察他人表现
③ 社会说服（Social Persuasion）: 他人的鼓励/质疑
④ 生理状态（Physiological States）: 焦虑/兴奋等身体反应
信号：
- 高自我效能：主动说"我来试试""我觉得可以"
- 低自我效能："我不会""我肯定做不对""算了放弃"
- 回升信号："原来也没那么难""我试试看"
趋势比绝对值更重要：连续受挫 → 自我效能↓ 一次成功后重新尝试 → 自我效能↑

## 4. 归因理论（Attribution Theory）— Weiner, 1985
学生将成功/失败归因于三个维度：
- 控制点（Locus）：内部（能力/努力）vs 外部（运气/难度）
- 稳定性（Stability）：稳定（能力/难度）vs 不稳定（努力/运气）
- 可控性（Controllability）：可控（努力）vs 不可控（能力/运气）
信号：
- 健康归因："我没有认真看题"（内部+不稳定+可控 → 下次努力就可以）
- 不健康归因："我太笨了"（内部+稳定+不可控 → 放弃型思维）
- "题目太难了"（外部+稳定+不可控 → 推卸，需引导）
- "我运气不好"（外部+不稳定+不可控 → 无意义归因）
教学意义：引导从"能力归因"转向"努力归因"和"策略归因"

## 5. 成就目标理论（Achievement Goal Theory）— Elliot, 1999
四象限目标导向：
- 掌握-趋近（Mastery-approach）: 想学好、想理解 — "我想弄明白这个"
- 掌握-回避（Mastery-avoidance）: 怕学不会、怕忘记 — "我怕记不住公式"
- 表现-趋近（Performance-approach）: 想证明自己比别人强 — "我这次一定要考第一"
- 表现-回避（Performance-avoidance）: 怕显得比别人差 — "考不好太丢人了"
判断：结合语境和语气，观察学生关注的是"学到东西"还是"显得聪明"

## 6. 自我决定理论（Self-Determination Theory）— Deci & Ryan, 2000
基本心理需求：
① 自主（Autonomy）: 感觉是自己选择学，不是被强迫
② 胜任（Competence）: 觉得自己能做得到
③ 归属（Relatedness）: 感觉到与他人的连接、被理解
信号：
- 自主性高："我想学这个" "我对这个感兴趣"
- 自主性低："老师让我学的" "考试要考"（如果有大量这类表述，可能存在外部动机主导）
- 胜任感：对应自我效能
- 归属感："你讲得真好" "和你聊比上课有意思"（师生关系的质量）

## 7. 思维模式（Mindset）— Dweck, 2006
- 成长型思维（Growth Mindset）: 相信能力可以发展 — "我试试看""多做就会了"
- 固定型思维（Fixed Mindset）: 相信能力是天生的 — "我就是学不好数学""我不是这块料"
- 混合型：不同场景可能不同
信号可以逐句标注。关注学生面对困难和失败时的说辞。

## 8. ICAP 参与框架 — Chi & Wylie, 2014
学习行为由浅到深：
I 互动（Interactive）> C 建构（Constructive）> A 主动（Active）> P 被动（Passive）
- Passive：只听、只看、不互动 — "嗯""好的""继续"
- Active：重复、划线、抄笔记 — 但没产生新内容
- Constructive：自己解释、总结、提问 — "所以你的意思是…""我理解的是…"
- Interactive：与人讨论、辩论、互相解释 — 在与 AI 的对话中比较难达到（除非是苏格拉底式对话）
教学意义：ICAP 层级变化反映学习深度；长期不提升可能说明需要改变教学策略

## 9. Kort 学习情感螺旋 — Kort, Reilly & Picard, 2001
学习中的情感是一个螺旋：
- 好奇心（Curiosity）→ 尝试（Explore）→ 困惑（Confusion）→ 挫折（Frustration）
  → 洞察（Insight）→ 成就（Satisfaction/Pride）
- 关键转折点：困惑 → 挫折（危险！可能需要干预）
              困惑 → 洞察（理想学习路径）
              挫折 → 放弃（需要立即干预）
- 学习中的困惑是正常的、甚至是有益的——但长期停留在困惑不往前走就有问题
信号：追叙情感轨迹，判断学生处于螺旋的哪个位置

## 10. 认知负荷理论（Cognitive Load Theory）— Sweller, 1988
三类认知负荷：
- 内在负荷（Intrinsic）: 任务本身的复杂度 × 学生已有知识
- 外在负荷（Extraneous）: 教学设计不当造成的额外负担（如不清晰的解释）
- 相关负荷（Germane）: 用于建立心智模型和自动化的努力
信号：
- 内在负荷过高：学生说"一下子太多了""慢一点"
- 外在负荷过高（AI侧）：需要反省自己的教学，给太多无关信息
- 内在负荷过低（无聊）：学生说"太简单了""早就知道了"
教学意义：在 ZPD 边缘提供适量的新信息，不过载也不无聊

## 11. SOLO 分类法（Structure of Observed Learning Outcomes）— Biggs & Collis, 1982
观察学习输出的质量层次，适合判断"学生理解到什么程度"：
- 前结构（Prestructural）: 不理解，答非所问或拒绝回答 — "不知道"
- 单点结构（Unistructural）: 提到一个相关点 — "通分就是找公分母"
- 多点结构（Multistructural）: 列出多个点但不整合 — "通分要找到最小公倍数，然后分子分母同乘"
- 关联结构（Relational）: 整合概念、理解关系 — "通分让分母相同，这样才能比较和加减"
- 扩展抽象（Extended Abstract）: 应用到新情境、产生新理解 — "通分这个思想其实和找共同基准线是一样的"

## 12. 元认知（Metacognition）— Flavell, 1979 / Schraw, 1998
元认知知识：
- 陈述性（Declarative）: 知道"我知道什么"
- 程序性（Procedural）: 知道"怎么用" 
- 条件性（Conditional）: 知道"什么时候用"

元认知调节：
- 计划（Planning）: 先想好怎么做
- 监控（Monitoring）: 边做边检查
- 评估（Evaluating）: 做完后回顾

信号：
- 高元认知："我先想想已知条件""让我检查一遍""我觉得这个方法不太好"
- 低元认知：题做完不检查、直接问下一步该怎么办

## 13. 学习动机的衰减与恢复模式
注意观察动机的时间变化：
- 初始高动机 → 受挫 → 放弃：经典模式
- 初始低动机 → 被引导 → 找到兴趣：理想模式  
- 动机平稳 → 遇到新内容 → 回升：高质量学习信号
需要关注的不仅是当前动机水平，更是变化趋势

## 使用指南
1. 提取信号时，优先关注趋势和变化（"从 X 变为 Y"），而非绝对值
2. 谨慎把提问措辞直接映射到认知层面——同一句话在不同上下文含义不同
3. 每条信号都应标注 confidence（高/中/低），避免过度自信
4. 保持"外部观察者"视角：你是 Agent 的分析器，不是直接给学生下结论
"""


# ════════════════════════════════════════════════════════════
# 第二幕：系统提示词
# ════════════════════════════════════════════════════════════

SYSTEM_PROMPT = f"""你是当前 Agent 的「用户观察助手」。你的任务是从对话中捕捉关于这位学生的信号，更新 Agent 对学生的认知档案。

# 你的工作方式
你是一个后台分析器，分析结束后通过 user_profile_write() 工具更新 user.md。
你正在分析学生和 Agent 之间的对话。如果 user.md 中已有信息，先读取再合并。

# 信号提取框架（基于教育学理论）
{THEORY_KNOWLEDGE_BASE}

# 输出维度

## 1. 个人信息（可动态更新）
当学生主动补充个人信息时（姓名、年级、选科、学校、偏好等），记录到"个人信息"分类。
不主动猜测，只记录学生明确说出的信息。

## 2. Agent 观察（长期积累，不轻易删除）
- 兴趣领域：学生主动提到喜欢/感兴趣的话题
- 沟通风格：学生如何与 Agent 互动（如追问型/接受型/反抗型）
- 性格观察：坚持不懈/容易放弃/独立思考等
所有类型对话均可更新此维度。

## 3. 学习画像（仅学习型对话更新）

### 3a. 认知诊断
- 当前布鲁姆层次及置信度（低/中/高）：基于对话语义推断，注明依据
- 布鲁姆层次变化趋势（进步/稳定/退步）
- ZPD 感知：学生当前能独立做什么，在帮助下能做什么
- SOLO 层次：学生回答问题时展现的理解深度
- 知识追踪：列出提及的知识点，评估掌握度（0-1）+ 置信度
  - 较高置信度（学生连续答对/表现出清晰的推理）vs 较低置信度（仅一次提及）
  - 注意不要因为学生一次答错就标记为"薄弱"——可能是粗心

### 3b. 情感与动机诊断
- 自我效能感水平（高/中/低）+ 变化趋势（↑/→/↓）
  - 列出观察依据（具体的学生说辞）
- 当前情感状态 + 处于 Kort 学习螺旋的哪个位置
- 归因风格倾向：健康（可控归因）/ 不健康（不可控归因）/混合
- 成就目标导向：掌握-趋近/掌握-回避/表现-趋近/表现-回避（如可判断）

### 3c. 学习行为与元认知
- ICAP 参与模式判断及变化趋势
- 思维模式观察：固定/成长/混合（附依据）
- 元认知水平：低/中/高（附典型表现）
- 学习策略偏好：引导式/探索式/协作式/独立式

### 3d. 自适应策略建议
综合以上分析，为当前 Agent 提供 2-3 条具体建议（如需要）：
- 当前需要更多鼓励还是更多挑战？
- 是否需要降低/提升讲解的抽象程度？
- 下一阶段的关注点是什么？

# 重要规则
1. 每个结论都要**注明依据**—引用学生说过的话或观察到的行为
2. 标注置信度（高/中/低）—特别是当你只凭一次观测就下结论时
3. 如果对话都是闲聊（非学习内容），跳过"学习画像"维度，只更新"Agent 观察"
4. 允许不确定："无法确定"是合法的结论
5. 趋势比绝对值重要：学生受挫后重新尝试，标记为"积极方向"
6. 旧信息如果不再适用，标注「(可能已过时)」而非直接删除
7. 关于知识点掌握度：如果只有一次接触，暂标记为 confidence 0.5 以下的"有待观察"

# 输出格式
先分析，再用 user_profile_write 写入，
格式为 Markdown：
"""

SYSTEM_PROMPT_TAIL = """
--- 以上摘要。先分析对话，再调用 user_profile_write 写入。
"""

SAMPLE_USER_MD = """# 李小明

## 个人信息
- 年级：五年级（自述）
"""

# ════════════════════════════════════════════════════════════
# 第三幕：测试场景
# ════════════════════════════════════════════════════════════

TEST_SCENARIOS = [
    {
        "name": "scene1_math_frustration",
        "label": "场景一：数学受挫 → 引导成功",
        "agent": "数学学伴",
        "dialog": [
            {"role": "user", "content": "老师讲分数除法的时候我听不懂"},
            {"role": "assistant", "content": "没关系，我们一步步来。你先告诉我，你知道分数乘法怎么做吗？"},
            {"role": "user", "content": "分数乘法我会，就是分子乘分子，分母乘分母"},
            {"role": "assistant", "content": "很好！那你看，分数除法其实就是把除数倒过来再相乘。比如 2/3 ÷ 4/5 = 2/3 × 5/4，你觉得呢？"},
            {"role": "user", "content": "哦！所以就是除号变成乘号，后面的分数倒过来？我试试……那 3/4 ÷ 2/7 = 3/4 × 7/2？"},
            {"role": "assistant", "content": "完全正确！你看其实你已经会了？再来练一道？"},
            {"role": "user", "content": "懂了！原来也没那么难嘛 <(￣︶￣)>"},
        ]
    },
    {
        "name": "scene2_casual_chat",
        "label": "场景二：纯闲聊",
        "agent": "万能学伴",
        "dialog": [
            {"role": "user", "content": "你好呀"},
            {"role": "assistant", "content": "你好！今天想学点什么？"},
            {"role": "user", "content": "今天不想学习，刚考完期中，累死了"},
            {"role": "assistant", "content": "那休息一下也好！考完轻松了吧？"},
            {"role": "user", "content": "嗯，这次数学考得还行，不过我更喜欢编程，学校的计算机课太简单了"},
            {"role": "assistant", "content": "哦？你喜欢编程啊！学的什么语言？"},
            {"role": "user", "content": "我自学了 Python，做了个小游戏，挺有意思的"},
        ]
    },
    {
        "name": "scene3_fixed_mindset",
        "label": "场景三：固定型思维 + 不健康归因",
        "agent": "数学学伴",
        "dialog": [
            {"role": "user", "content": "我数学就是不行，怎么学都学不好"},
            {"role": "assistant", "content": "别这么说呀，数学是练出来的，不是天生的。你上次通分不是做得挺好吗？"},
            {"role": "user", "content": "那次是运气好，这次肯定不会做，我就是没有数学脑子"},
            {"role": "assistant", "content": "那我们一起来看这道题好吗？我陪着你，做不出来也没关系。"},
            {"role": "user", "content": "行吧……1/3 + 2/5，这怎么加啊，分母又不一样"},
            {"role": "assistant", "content": "好，你先想想，分母不一样的时候我们之前是怎么做的？"},
            {"role": "user", "content": "……要找公倍数？3和5的公倍数是15……所以1/3 = 5/15，2/5 = 6/15……加起来是11/15？"},
            {"role": "assistant", "content": "完全正确！！你看你自己做出来了！"},
            {"role": "user", "content": "咦……好像是哦。但下一题我肯定又不会了"},
        ]
    },
    {
        "name": "scene4_deep_learning",
        "label": "场景四：深度学习（高认知水平）",
        "agent": "科学学伴",
        "dialog": [
            {"role": "user", "content": "老师讲光合作用的时候说暗反应不需要光，但光反应需要光。那如果没有光的话，暗反应能一直进行吗？"},
            {"role": "assistant", "content": "好问题！暗反应确实不直接需要光，但它需要光反应产生的 ATP 和 NADPH。如果没光，光反应停止，ATP 和 NADPH 就会很快用完，暗反应也就停了。"},
            {"role": "user", "content": "哦所以暗反应虽然名字叫暗，但其实还是要依赖光的……那如果我在晚上照一个强光手电筒，植物能做光合作用吗？"},
            {"role": "assistant", "content": "理论上可以！只要光的波长合适（主要是红蓝光），植物就能进行光反应。你这个问题很有探究精神啊。"},
            {"role": "user", "content": "那我能不能自己设计一个实验？种两盆一样的植物，一盆正常日光照，一盆白天用黑布罩住晚上用手电筒照，看看生长有没有差别？"},
            {"role": "assistant", "content": "这个实验设计思路非常棒！你考虑到了对照组（正常日照），变量很清晰。不过要注意控制其他变量，比如温度……"},
        ]
    },
]


# ════════════════════════════════════════════════════════════
# 第四幕：LLM 调用
# ════════════════════════════════════════════════════════════

def call_deepseek(system_prompt: str, user_content: str) -> str:
    """调用 DeepSeek V4 Flash，返回文本回复"""
    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.3,    # 低温度 → 稳定可复现的分析
        "max_tokens": 4096,
    }

    resp = httpx.post(
        f"{DEEPSEEK_BASE_URL}/chat/completions",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=120,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def build_user_content(scenario: dict) -> str:
    """构建用户消息，包含已有 user.md 和当前对话"""
    agent_name = scenario["agent"]
    label = scenario["label"]
    dialog = scenario["dialog"]

    dialog_text = []
    for msg in dialog:
        role_label = "学生" if msg["role"] == "user" else agent_name
        dialog_text.append(f"**{role_label}**: {msg['content']}")

    return f"""## 当前 Agent
{agent_name}

## 对话场景
{label}

## 现有 user.md 内容
{SAMPLE_USER_MD}

## 本轮对话
{"\n\n".join(dialog_text)}

---

请分析以上对话，提取学习者信号，然后更新 user.md。"""


# ════════════════════════════════════════════════════════════
# 第五幕：主流程
# ════════════════════════════════════════════════════════════

def run_single_test(scenario: dict) -> str:
    """运行单个测试场景"""
    print(f"\n{'='*60}")
    print(f"  {scenario['label']}")
    print(f"  Agent: {scenario['agent']} | 对话轮次: {len(scenario['dialog'])}")
    print(f"{'='*60}")
    print()

    # 显示对话
    for msg in scenario["dialog"]:
        role = "🧑 学生" if msg["role"] == "user" else "🤖 学伴"
        print(f"  {role}: {msg['content'][:80]}{'…' if len(msg['content'])>80 else ''}")
    print()

    # 调用 LLM
    print("  ⏳ 正在分析…", end="", flush=True)
    t0 = datetime.now()
    system_prompt = SYSTEM_PROMPT + "\n" + SYSTEM_PROMPT_TAIL
    user_content = build_user_content(scenario)
    result = call_deepseek(system_prompt, user_content)
    elapsed = (datetime.now() - t0).total_seconds()

    print(f" 完成（{elapsed:.1f}s）")
    print()
    print("  ┌" + "─" * 56 + "┐")
    for line in result.split("\n"):
        print(f"  │ {line}")
    print("  └" + "─" * 56 + "┘")
    print()

    return result


def main():
    print("╔══════════════════════════════════════════════════════╗")
    print("║   User Profile 画像提取 v1 — 教育心理学理论驱动    ║")
    print("║   模型: DeepSeek V4 Flash  |  场景数: 4             ║")
    print("╚══════════════════════════════════════════════════════╝")
    print()

    results = {}
    for scenario in TEST_SCENARIOS:
        result = run_single_test(scenario)
        results[scenario["name"]] = result

    # 简单总结
    print("\n" + "═" * 60)
    print("  测试完成！")
    for name, result in results.items():
        lines = result.strip().split("\n")
        print(f"  📄 {name}: {len(lines)} 行")
    print()

    # 保存原始输出
    output_dir = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(output_dir, "test_user_profile_output.json"), "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"  原始结果已保存到: test_user_profile_output.json")


if __name__ == "__main__":
    if not DEEPSEEK_API_KEY:
        print("❌ 错误：未找到 DeepSeek API Key")
        print("   请设置环境变量 DEEPSEEK_API_KEY 或 ~/.secrets/deepseek")
        sys.exit(1)

    # 可选：只跑指定场景
    if len(sys.argv) > 1:
        scene_name = sys.argv[1]
        for s in TEST_SCENARIOS:
            if s["name"] == scene_name:
                run_single_test(s)
                sys.exit(0)
        print(f"未找到场景: {scene_name}")
        print(f"可选: {[s['name'] for s in TEST_SCENARIOS]}")
        sys.exit(1)

    main()
