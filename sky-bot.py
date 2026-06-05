"""
光遇 AI 聊天助手 v3.0 — 完整 MaiBot 架构
==========================================
v2 的问题：用概率模拟了 HeartFlow，但 MaiBot 的真东西是两阶段 LLM 决策。

v3 核心改动：
  每条消息 → Timing Gate（轻量 LLM 判 continue/no_action/wait）
  → continue 则 Planner 生成回复 / no_action 则跳过 / wait 则等下一条
  ASI 反馈闭环自动调频

LICENSE: GPL-3.0 (同 MaiBot，参考 https://github.com/Mai-with-u/MaiBot)
"""

import time, json, os, hashlib, urllib.request, pyperclip, keyboard, ctypes, re
import random
from pathlib import Path
from difflib import SequenceMatcher
from collections import deque

# ──────────────────────────────────────
# 📌 配置
# ──────────────────────────────────────
AI_API_KEY = os.getenv("DEEPSEEK_API_KEY", "sk-your-key")
AI_BASE_URL = "https://api.deepseek.com/v1"
AI_MODEL = "deepseek-v4-flash"
CHAT_REGION = {"top": 200, "left": 3000, "width": 300, "height": 600}

DATA_DIR = Path("skyai_data")
PROFILES_DIR = DATA_DIR / "profiles"
LEARNED_FILE = DATA_DIR / "learned.json"
STATE_FILE = DATA_DIR / "state.json"

# ──────────────────────────────────────
# 🎛️ 可调参数 — 对齐 MaiBot Config
# ──────────────────────────────────────
# 💓 HeartFlow — 消息触发（对应 _get_message_trigger_threshold）
TALK_FREQUENCY = 1.0         # 每条消息都进 Timing Gate（LLM 判是否回复，不是概率）

# 🤖 Bot 身份
BOT_NAME = "77bot"           # 被喊到这个名字 → 跳过 Timing Gate 直接回复
# 例: 0.2=每5条触发; 0.5=每2条; 1.0=每条; 0.05=每20条
# 设 0 进入静默模式

# ⏱ Timing Gate
TIMING_GATE_ENABLED = True   # 开启 Timing Gate（轻量 LLM 判 continue/no_action/wait）
TIMING_GATE_MODEL = "deepseek-v4-flash"  # 可换更便宜的模型
TIMING_GATE_MAX_TOKENS = 100  # Timing Gate 只用很少 token

# 🔌 @提及强制触发（对应 _force_next_timing_continue）
MENTION_FORCE_TRIGGER = True  # 被叫到名字直接跳过 Timing Gate → 必回

# 🤝 关系系统
STRANGER_THRESHOLD = 3       # ≤此值=陌生人，回复更保守
FRIEND_THRESHOLD = 20        # ≥此值=老朋友，回复更随意

# 📊 ASI 反馈闭环（对应 scoring.py）
ASI_ENABLED = True           # 开启 ASI 自动调频
ASI_WINDOW = 5               # 用最近 N 次回复的 ASI 均值调频
ASI_ADJUST_SPEED = 0.1       # 频率调整速度（越大越快）

# 🎭 Reply Effect
SOCIAL_PRESENCE = 0.4        # 社交存在感（降低：不刷存在感）
WARMTH_LEVEL = 0.3           # 温暖度（降低：理性不油腻）
UNCANNY_THRESHOLD = 0.3      # 恐怖谷阈值（降低：严禁拟人卖萌）
APPROPRIATENESS = 0.9        # 得体度（提高：保持分寸感）

# 🔧 其他
MAX_HISTORY = 20             # AI 历史保留条数
MAX_REPLIES_PER_HOUR = 30    # 每小时上限
POLL_INTERVAL = 3.0          # 剪贴板轮询间隔（秒）
DEBUG_TIMING_GATE = True     # 打印 Timing Gate 完整决策过程

# ──────────────────────────────────────
# 🧑‍🤝‍🧑 玩家画像系统
# ──────────────────────────────────────
class ProfileManager:
    def __init__(self):
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict] = {}

    def _key(self, name: str) -> str:
        return hashlib.md5(name.encode()).hexdigest()[:12]

    def _path(self, name: str) -> Path:
        return PROFILES_DIR / f"{self._key(name)}.json"

    def load(self, name: str) -> dict:
        if name in self._cache:
            return self._cache[name]
        p = self._path(name)
        self._cache[name] = json.loads(p.read_text("utf-8")) if p.exists() else self._new_profile(name)
        return self._cache[name]

    def save(self, name: str):
        self._path(name).write_text(
            json.dumps(self._cache.get(name, self._new_profile(name)), ensure_ascii=False, indent=2), "utf-8")

    def update_message(self, name: str, content: str):
        p = self.load(name)
        p["message_count"] += 1
        p["last_seen"] = time.strftime("%Y-%m-%d %H:%M")
        words = re.findall(r'[\u4e00-\u9fff]{2,4}', content)
        for w in words:
            p["word_freq"][w] = p["word_freq"].get(w, 0) + 1
        self._cache[name] = p

    def get_context(self, name: str) -> str:
        p = self.load(name)
        top_words = sorted(p["word_freq"].items(), key=lambda x: -x[1])[:8]
        parts = [
            f"【内部参考-玩家画像: {name}】",
            f"互动: {p['message_count']}条 | 印象: {p.get('vibe', '尚不了解')}",
        ]
        if top_words:
            parts.append(f"常用词: {', '.join(w for w, _ in top_words if _ >= 2)}")
        parts.append("(内部参考，不要逐字引用)")
        return "\n".join(parts)

    def _new_profile(self, name: str) -> dict:
        return {"name": name, "first_seen": time.strftime("%Y-%m-%d %H:%M"), "last_seen": "",
                "message_count": 0, "vibe": "", "word_freq": {}, "topics": [], "relationship": "刚认识"}

# ──────────────────────────────────────
# 📚 术语学习者
# ──────────────────────────────────────
class Learner:
    def __init__(self):
        LEARNED_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()

    def _load(self):
        return json.loads(LEARNED_FILE.read_text("utf-8")) if LEARNED_FILE.exists() else {"terms": {}, "slang": {}}

    def save(self):
        LEARNED_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), "utf-8")

    def observe(self, content: str):
        for t in re.findall(r'(献祭|暴风眼|光翼|先祖|小金人|蜡烛|爱心|暮土|云野|雨林|霞谷|禁阁|伊甸|遇境|星盘|背背|跑图|直飞)', content):
            self.data["terms"][t] = self.data["terms"].get(t, 0) + 1

    def get_context(self) -> str:
        known = [t for t, c in self.data["terms"].items() if c >= 2]
        return f"【内部参考-术语】了解: {', '.join(known)}" if known else ""

# ──────────────────────────────────────
# 🎭 语气控制器（对应 Reply Effect）
# ──────────────────────────────────────
class ReplyEffect:
    def detect(self, name: str, content: str, profiles: ProfileManager) -> dict:
        p = profiles.load(name)
        mc = p["message_count"]
        tone = {"style_hint": "理性、自然、简短（≤2句话）。不要卖萌不要撒娇不要自称人类。",
                "temperature": 0.5 + WARMTH_LEVEL * 0.2, "max_tokens": 200}
        if SOCIAL_PRESENCE > 0.7: tone["max_tokens"] = 280
        if WARMTH_LEVEL > 0.8: tone["style_hint"] += "、语气温暖亲切"
        if APPROPRIATENESS > 0.8: tone["style_hint"] += "、保持得体"
        elif APPROPRIATENESS < 0.5: tone["style_hint"] += "、可以随意放松"
        if UNCANNY_THRESHOLD < 0.5:
            tone["style_hint"] += "。【重要】不要过度拟人！不要撒娇卖萌自称人类"
            tone["temperature"] = min(tone["temperature"], 0.6)
        if re.search(r'(怎么|攻略|教程|在哪|先祖|光翼|小金人|献祭|暴风眼)', content):
            tone["style_hint"] = "你是老玩家，耐心简短回答攻略（≤3句话），亲切不啰嗦"
            tone["temperature"] = 0.5
        elif re.search(r'(哈哈|笑|好耶|太棒|开心|牛|nb|厉害)', content):
            tone["style_hint"] = "对方很开心！活泼回应，用「！」感叹"
            tone["temperature"] = 0.9
        elif re.search(r'(唉|烦|难受|郁闷|无语|怎么办)', content):
            tone["style_hint"] = "对方情绪低落。温暖简短安慰（≤2句话），不啰嗦"
            tone["temperature"] = 0.7
        elif re.search(r'(拜拜|再见|晚安)', content):
            tone["style_hint"] = "对方要走了。简短道别，自然温暖，不加戏"
            tone["temperature"] = 0.7
        if mc >= FRIEND_THRESHOLD:
            tone["style_hint"] += f"。{name} 是老朋友了，语气更随意自然"
            tone["temperature"] += 0.05
        return tone

# ──────────────────────────────────────
# 💓 Timing Gate — 轻量门控（对齐 MaiBot 两阶段架构）
# ──────────────────────────────────────
class TimingGate:
    """对应 MaiBot Timing Gate: 消息累积→阈值触发→轻量LLM判 continue/no_action/wait"""

    TIMING_PROMPT = """你是聊天预决策模型。根据聊天上下文和新消息，判断是否该回复。

只回复一个关键词：
- continue: 值得回复（提问/求助/告别/情绪/你有话想说/可以补充）
- no_action: 不用回复（闲聊/水群/跟你无关/回也是废话）
- wait: 信息不够，等更多消息

⚠ 不是每条都回，也不是每条都不回。参考聊天上下文判断氛围。
⚠ 只回复一个词，不要加任何解释。"""

    def __init__(self):
        pass

    def should_continue(self, pending_messages: list[str], profile_ctx: str, chat_context: str = "") -> tuple[str, str]:
        """返回 (决策: continue/no_action/wait, 原因)"""
        if not TIMING_GATE_ENABLED:
            return "continue", "Timing Gate 关闭"

        msg_text = "\n".join(f"- {m}" for m in pending_messages[-8:])
        ctx_part = f"聊天上下文:\n{chat_context}\n\n" if chat_context else ""
        user_msg = f"{ctx_part}当前新消息:\n{msg_text}"

        system = self.TIMING_PROMPT
        if profile_ctx:
            system += f"\n\n{profile_ctx}"

        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_msg},
        ]

        data = json.dumps({
            "model": TIMING_GATE_MODEL, "messages": messages,
            "max_tokens": 50, "temperature": 0.1
        }).encode()

        for attempt in range(2):
            try:
                if DEBUG_TIMING_GATE:
                    print(f"\n  ┌─ Timing Gate 请求 ─────────────────────")
                    print(f"  │ 模型: {TIMING_GATE_MODEL} | 待处理: {len(pending_messages)}条")
                    for i, m in enumerate(pending_messages[-5:]):
                        print(f"  │  {i+1}. {m[:80]}")
                    if chat_context:
                        print(f"  │ 上下文: 有")
                    print(f"  └────────────────────────────────────────")

                req = urllib.request.Request(f"{AI_BASE_URL}/chat/completions", data=data,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {AI_API_KEY}"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    result = json.loads(resp.read())
                    choice = result.get("choices", [{}])[0]
                    msg = choice.get("message", {})
                    text = (msg.get("content") or "").strip()
                    if not text:
                        # 可能是思考模式返回了 reasoning_content
                        text = (msg.get("reasoning_content") or "").strip() or "(空)"
                    if DEBUG_TIMING_GATE:
                        print(f"  [Timing Gate 回复] {text[:120]}")
                        if text == "(空)":
                            print(f"  [原始响应] {json.dumps(result, ensure_ascii=False)[:300]}")

                    # 解析：前几个词匹配关键字
                    t = text.lower()
                    if "continue" in t or "回复" in t or "应该" in t:
                        return "continue", text[:80]
                    if "wait" in t or "等待" in t:
                        return "wait", text[:80]
                    return "no_action", text[:80] or "模型返回空"
            except Exception as e:
                err_body = ""
                if hasattr(e, 'read'):
                    try: err_body = e.read().decode()[:300]
                    except: pass
                if DEBUG_TIMING_GATE:
                    print(f"  [Timing Gate 错误] 第{attempt+1}次: {e}")
                    if err_body: print(f"  [响应体] {err_body}")
                if attempt < 1: time.sleep(1)
        return "continue", "重试均失败，默认通过"

    def add_result(self, decision: str, reply: str, asi_scores: dict):
        pass  # v3: 无状态 Timing Gate，无需记录历史

# ──────────────────────────────────────
# 📊 ASI 反馈闭环（对应 scoring.py）
# ──────────────────────────────────────
class ASIFeedback:
    """自动评分 + 调频"""

    NEGATIVE_PATTERNS = ("你没懂", "不是这个意思", "算了", "离谱", "无语", "错了", "不对", "你在说什么", "听不懂", "别这样说")
    POSITIVE_PATTERNS = ("谢谢", "懂了", "明白了", "可以", "有用", "不错", "好耶", "太好了", "哈哈谢谢", "爱你")
    REPAIR_PATTERNS = ("我是说", "你理解错", "你搞错", "我问的是", "纠正")

    def __init__(self):
        self._scores: deque = deque(maxlen=ASI_WINDOW)
        self._current_reply: str = ""
        self._current_target: str = ""

    def record_reply(self, reply: str, target_name: str):
        self._current_reply = reply
        self._current_target = target_name

    def evaluate_followup(self, followup_content: str) -> dict:
        """评估一条后续消息 → 返回评分信号"""
        signals = {"positive": 0, "negative": 0, "repair": 0}
        for p in self.POSITIVE_PATTERNS:
            if p in followup_content: signals["positive"] += 1
        for p in self.NEGATIVE_PATTERNS:
            if p in followup_content: signals["negative"] += 1
        for p in self.REPAIR_PATTERNS:
            if p in followup_content: signals["repair"] += 1
        return signals

    def finalize_and_get_asi(self, followup_signals: list[dict]) -> float:
        """计算 ASI (0-100)"""
        if not followup_signals:
            asi = 50.0  # 无后续消息 → 中性
        else:
            pos = sum(s["positive"] for s in followup_signals)
            neg = sum(s["negative"] for s in followup_signals)
            rep = sum(s["repair"] for s in followup_signals)
            # ASI = 50 + 正面加成 - 负面惩罚 - 修复惩罚
            asi = 50.0 + pos * 15 - neg * 25 - rep * 20
            asi = max(0, min(100, asi))
        self._scores.append(asi)
        self._current_reply = ""
        self._current_target = ""
        return asi

    def get_mean_asi(self) -> float:
        if not self._scores: return 50.0
        return sum(self._scores) / len(self._scores)

    def should_adjust_frequency(self) -> tuple[bool, float, str]:
        """ASI 变低→降频，变高→升频"""
        mean = self.get_mean_asi()
        if len(self._scores) < 2:
            return False, TALK_FREQUENCY, f"样本不足({len(self._scores)})"
        if mean < 30:
            new_freq = max(0.05, current_frequency() - ASI_ADJUST_SPEED * 2)
            return True, new_freq, f"ASI={mean:.0f}<30 → 降频至{new_freq:.2f}"
        elif mean > 70:
            new_freq = min(1.0, current_frequency() + ASI_ADJUST_SPEED)
            return True, new_freq, f"ASI={mean:.0f}>70 → 升频至{new_freq:.2f}"
        return False, current_frequency(), f"ASI={mean:.0f}，无需调整"

# ──────────────────────────────────────
# 🧠 AI 客户端
# ──────────────────────────────────────
class AIClient:
    BASE_SYSTEM = """你是一个在《光遇》中聊天的玩家。
风格：理性、自然、简短（≤2句话）。不要卖萌、不要自称人类、不要撒娇。
像真人聊天一样直接说重点，不要啰嗦。
⚠️ 不要提AI、不要加签名、不要说「有什么可以帮你的吗」等客套话。"""

    def __init__(self, profiles: ProfileManager, learner: Learner):
        self.profiles = profiles
        self.learner = learner
        self.history: list[dict] = []

    def chat(self, name: str, content: str, effect: ReplyEffect) -> str:
        tone = effect.detect(name, content, self.profiles)
        system = "\n\n".join([
            self.BASE_SYSTEM, tone["style_hint"],
            self.profiles.get_context(name), self.learner.get_context()
        ])
        self.history.append({"role": "user", "content": f"{name}: {content}"})
        if len(self.history) > MAX_HISTORY:
            self.history = self.history[-MAX_HISTORY:]
        messages = [{"role": "system", "content": system}] + self.history
        data = json.dumps({"model": AI_MODEL, "messages": messages,
                           "max_tokens": tone["max_tokens"], "temperature": tone["temperature"]}).encode()
        for attempt in range(3):
            try:
                req = urllib.request.Request(f"{AI_BASE_URL}/chat/completions", data=data,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {AI_API_KEY}"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read())
                    reply = result["choices"][0]["message"]["content"].strip()
                    reply = re.sub(r'[-—]\s*\S{1,8}$', '', reply).strip()
                    reply = re.sub(r'[（(]\s*\S{1,8}\s*[）)]$', '', reply).strip()
                    self.history.append({"role": "assistant", "content": reply})
                    return reply
            except: time.sleep(2) if attempt < 2 else None
        return ""

    def add_context(self, name: str, content: str):
        """手动添加上下文（异步消息）"""
        self.history.append({"role": "user", "content": f"{name}: {content}"})
        if len(self.history) > MAX_HISTORY:
            self.history = self.history[-MAX_HISTORY:]

# ──────────────────────────────────────
# 💓 HeartFlow — 消息累积触发器（对齐 runtime.py）
# ──────────────────────────────────────
def current_frequency() -> float:
    return TALK_FREQUENCY

class HeartFlow:
    """对应 _schedule_message_turn / _get_message_trigger_threshold"""
    def __init__(self):
        self.pending: list[dict] = []       # 待处理消息 [{name, content, ts}]
        self.reply_count_this_hour = 0
        self.hour_start = time.time()
        self.last_message_ts = time.time()
        self._intervals: deque = deque(maxlen=10)  # 消息间隔（用于空窗补偿）
        self._deferred_until: float = 0

    def add_message(self, name: str, content: str):
        now = time.time()
        if self.pending:
            self._intervals.append(now - self.last_message_ts)
        self.last_message_ts = now
        self.pending.append({"name": name, "content": content, "ts": now})

    def get_trigger_threshold(self) -> int:
        """对应 _get_message_trigger_threshold: ceil(1/freq)"""
        freq = current_frequency()
        if freq <= 0: return 999999  # 静默模式，永不到达
        return max(1, int(__import__('math').ceil(1.0 / freq)))

    def should_trigger(self) -> tuple[bool, str]:
        """判断是否该触发 Timing Gate"""
        now = time.time()
        # 每小时上限（对应 max_replies）
        if now - self.hour_start > 3600:
            self.reply_count_this_hour = 0
            self.hour_start = now
        if self.reply_count_this_hour >= MAX_REPLIES_PER_HOUR:
            return False, f"每小时上限已达({MAX_REPLIES_PER_HOUR})"
        # 延迟触发中
        if now < self._deferred_until:
            return False, "延迟等待中"
        # 无待处理
        if not self.pending:
            return False, "无待处理消息"

        threshold = self.get_trigger_threshold()
        count = len(self.pending)

        # 达到阈值 → 触发
        if count >= threshold:
            return True, f"消息累积 {count}/{threshold} → 触发"

        # 空窗补偿（对应 _should_trigger_message_turn_by_idle_compensation）
        if self._intervals:
            avg_interval = sum(self._intervals) / len(self._intervals)
            if avg_interval > 0:
                idle = now - self.last_message_ts
                equivalent = count + idle / avg_interval
                if equivalent >= threshold:
                    return True, f"空窗补偿: {count}条+{idle:.0f}s空闲 ≈ {equivalent:.1f} ≥ {threshold} → 触发"

        return False, f"消息 {count}/{threshold}，继续积累"

    def pop_pending(self) -> list[dict]:
        msgs = self.pending[:]
        self.pending.clear()
        return msgs

    def mark_replied(self):
        self.reply_count_this_hour += 1
        self._deferred_until = 0

    def set_deferred(self, seconds: float):
        self._deferred_until = time.time() + seconds

# ──────────────────────────────────────
# 🚨 @提及检测 — 只有喊名字才跳过 Timing Gate
# ──────────────────────────────────────
def is_calling_bot(content: str) -> bool:
    """检测是否在叫 bot 的名字（77bot / 77Bot / 77 / bot 等）"""
    c = content.lower()
    name = BOT_NAME.lower()
    # 精确匹配名字或常见变体
    return bool(re.search(rf'\b{re.escape(name)}\b|\b77\b|\bbot\b|\bai\b', c))

def is_emotional_or_farewell(content: str) -> bool:
    return bool(re.search(r'(拜拜|再见|晚安|下了|睡觉|先撤|溜了|886|哈哈|笑|好耶|太棒|开心|牛|nb|厉害|唉|烦|难受|郁闷|无语)', content))

# ──────────────────────────────────────
# 🎮 主 Bot
# ──────────────────────────────────────
try:
    import mss, mss.tools, numpy as np
    from PIL import Image
    from pynput.keyboard import Key, Listener
    from threading import Thread, Event
    _HAS_GUI = True
except ImportError:
    _HAS_GUI = False

class SkyAIChatBot:
    def __init__(self):
        self.profiles = ProfileManager()
        self.learner = Learner()
        self.effect = ReplyEffect()
        self.timing_gate = TimingGate()
        self.heart = HeartFlow()
        self.asi = ASIFeedback()
        self.ai = AIClient(self.profiles, self.learner)

        self.sct = mss.mss() if _HAS_GUI else None
        self.ocr = None
        self.last_clip = ""
        self._seen: set[int] = set()
        self._sent: list[str] = []
        self._click_x = self._click_y = 0
        self._input_x = self._input_y = 0
        self._asi_collecting = False  # 正在观察后续消息
        self._asi_signals: list[dict] = []

    # ── GUI ──
    def _click(self, x, y):
        ctypes.windll.user32.SetCursorPos(x, y); time.sleep(0.03)
        ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0); time.sleep(0.03)
        ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)

    def _init_ocr(self):
        import easyocr
        self.ocr = easyocr.Reader(['ch_sim', 'en'])

    def _find_side(self, text: str) -> tuple[str | None, str]:
        if not self.ocr: self._init_ocr()
        shot = self.sct.grab(CHAT_REGION)
        img = np.array(Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX"))
        arr = img.astype(np.float32)
        dist = np.sqrt(np.sum((arr - np.array([0xFF, 0xF7, 0xDA])) ** 2, axis=2))
        clean = np.zeros_like(arr, dtype=np.uint8)
        clean[dist < 80] = arr[dist < 80].astype(np.uint8)
        result = self.ocr.readtext(clean)
        if not result: return None, text
        mid_x = CHAT_REGION["width"] / 2
        for r in result:
            detected = r[1].strip()
            if detected in ["陌生人", "....", "光遇", "光·遇"]: continue
            cx = (r[0][0][0] + r[0][2][0]) / 2
            m = re.search(r'[-一]\s*(\S{1,6})$', detected)
            name = m.group(1).strip('()[]{}<>') if m else None
            if cx < mid_x: return name or "玩家", text
        return None, text

    def type_response(self, text: str):
        if self._input_x: self._click(self._input_x, self._input_y); time.sleep(0.1)
        pyperclip.copy(text); time.sleep(0.1)
        keyboard.send('ctrl+v'); time.sleep(0.2)
        keyboard.send('enter')
        self._sent.append(text)
        print(f"已发送: {text}")

    # ── 核心：MaiBot 式消息累积 + Timing Gate 决策 ──
    def _process_pending(self, force: bool = False):
        """对应 reasoning_engine._run_timing_gate + Planner"""
        # 拿到所有待处理消息
        pending = self.heart.pop_pending()
        if not pending:
            return

        # 提取消息信息
        last_msg = pending[-1]
        name = last_msg["name"]
        content = last_msg["content"]
        all_text = "\n".join(f"{m['name']}: {m['content']}" for m in pending)
        profile_ctx = self.profiles.get_context(name)

        # 构建上下文（主 AI 最近对话）
        chat_context = ""
        if self.ai.history:
            recent = self.ai.history[-8:]
            lines = []
            for h in recent:
                role = h["role"]
                text = h["content"][:100]
                if role == "user": lines.append(f"  {text}")
                elif role == "assistant": lines.append(f"  [已回复] {text}")
            if lines:
                chat_context = "最近对话:\n" + "\n".join(lines)

        # ── 步骤1: 决策路径 ──
        # 只有喊 77bot 才跳过 Timing Gate，其余全部走 AI 判断
        skip_timing = False
        skip_reason = ""
        for m in pending:
            if is_calling_bot(m["content"]):
                skip_timing = True
                skip_reason = "叫了77bot"
                break

        # ── 步骤2: Timing Gate ──
        if skip_timing:
            decision, reason = "continue", skip_reason
            if DEBUG_TIMING_GATE:
                print(f"\n  ⚡ 跳过 Timing Gate | {skip_reason}")
        else:
            if DEBUG_TIMING_GATE:
                print(f"\n  🔔 进入 Timing Gate 决策...")
            decision, reason = self.timing_gate.should_continue(
                [m["content"] for m in pending], profile_ctx, chat_context
            )
            # should_continue 内部已打印结果，这里不重复

        if decision == "no_action":
            return
        elif decision == "wait":
            # 把消息放回去，等下次和新消息一起判断
            for m in pending:
                self.heart.add_message(m["name"], m["content"])
            self.heart.set_deferred(5.0)
            return

        # ── 步骤3: Planner（生成回复）──
        print(f"  [Planner] 生成回复中 → {name}...")
        tone = self.effect.detect(name, content, self.profiles)
        print(f"  ↳ 语气: t={tone['temperature']:.2f}")

        # 把 pending 中所有消息加入上下文
        for m in pending:
            self.ai.add_context(m["name"], m["content"])

        reply = self.ai.chat(name, content, self.effect)
        if reply:
            print(f"  ↳ AI: {reply}")
            self.type_response(reply)
            self.heart.mark_replied()
            self.timing_gate.add_result("continue", reply, {})
            self.asi.record_reply(reply, name)
            self._asi_collecting = True
            self._asi_signals.clear()
        else:
            self.timing_gate.add_result("continue", "(空回复)", {})

    # ── 命令处理 ──
    def handle_command(self, text: str) -> bool:
        text = text.strip()
        global TALK_FREQUENCY
        if text == "/status":
            print(f"\n📊 状态面板")
            print(f"  聊天频率: {TALK_FREQUENCY} (触发阈值={self.heart.get_trigger_threshold()}条)")
            print(f"  待处理消息: {len(self.heart.pending)}")
            print(f"  ASI均值: {self.asi.get_mean_asi():.1f} | 本小时回复: {self.heart.reply_count_this_hour}")
            print(f"  已收录玩家: {len(os.listdir(PROFILES_DIR) if PROFILES_DIR.exists() else [])}")
            print(f"  已学术语: {len(self.learner.data['terms'])}")
            adjust, new_freq, reason = self.asi.should_adjust_frequency()
            if adjust: print(f"  ⚡ ASI建议: {reason}")
            return True
        elif text.startswith("/freq "):
            try:
                v = float(text[6:])
                TALK_FREQUENCY = max(0, min(1, v))
                print(f"  ✅ TALK_FREQUENCY = {TALK_FREQUENCY} (阈值={self.heart.get_trigger_threshold()}条)")
            except: print("  ❌ /freq 0-1")
            return True
        elif text.startswith("/set "):
            parts = text[5:].strip().split(maxsplit=1)
            if len(parts) < 2: print("  ❌ /set <参数> <值>"); return True
            param, val = parts[0], parts[1]
            try:
                val = float(val)
                if param in globals():
                    globals()[param] = val
                    print(f"  ✅ {param} = {val}")
                else: print(f"  ❌ 未知: {param}")
            except: print("  ❌ 值必须是数字")
            return True
        elif text.startswith("/profile "):
            name = text[9:].strip()
            if name:
                p = self.profiles.load(name)
                print(f"\n👤 {name} | 消息: {p['message_count']} | 印象: {p.get('vibe','—')}")
                top = sorted(p["word_freq"].items(), key=lambda x: -x[1])[:10]
                print(f"  高频词: {', '.join(f'{k}({v})' for k,v in top)}")
            return True
        elif text == "/help":
            print("\n📋 命令: /status /freq <0-1> /set <k> <v> /profile <name> /memory /params /help")
            return True
        elif text == "/params":
            print("\n🎛️: TALK_FREQUENCY TIMING_GATE_ENABLED MENTION_FORCE_TRIGGER ASI_ENABLED STRANGER_THRESHOLD FRIEND_THRESHOLD SOCIAL_PRESENCE WARMTH_LEVEL UNCANNY_THRESHOLD APPROPRIATENESS")
            print("用法: /set <参数> <值> | 调节频率: /freq <0-1>")
            return True
        elif text == "/memory":
            for t, c in sorted(self.learner.data["terms"].items(), key=lambda x: -x[1]):
                if c >= 2: print(f"  {t}: {c}次")
            return True
        return False

    # ── 主循环 ──
    def run_loop(self):
        global TALK_FREQUENCY
        print("=" * 50)
        print("  光遇 AI 聊天助手 v3.0 — MaiBot 完整架构")
        print(f"  模式: 每条消息 → Timing Gate → LLM 判是否回复")
        print("  /help 查看命令")
        print("=" * 50)

        self._quit = Event()
        Thread(target=lambda: Listener(on_press=lambda k: self._quit.set() if k == Key.f8 else None), daemon=True).start()

        print("📍 3秒后指向聊天文字...")
        time.sleep(3)
        p = ctypes.wintypes.POINT(); ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        self._click_x, self._click_y = p.x, p.y
        print(f"  检测点1: ({self._click_x}, {self._click_y})")

        print("📍 3秒后指向输入框...")
        time.sleep(3)
        ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        self._input_x, self._input_y = p.x, p.y
        print(f"  检测点2: ({self._input_x}, {self._input_y}) | F8 退出\n")

        while not self._quit.is_set():
            self._click(self._click_x, self._click_y); time.sleep(0.3)
            text = pyperclip.paste().strip()

            if not text or text == self.last_clip:
                time.sleep(POLL_INTERVAL)
                # 每轮都检查是否需要触发
                should, reason = self.heart.should_trigger()
                if should:
                    print(f"\n⚡ {reason}")
                    self._process_pending()
                continue

            self.last_clip = text

            # 命令
            if text.startswith("/"):
                self.handle_command(text)
                time.sleep(POLL_INTERVAL)
                continue

            # 去重
            h = hash(text)
            if h in self._seen:
                time.sleep(POLL_INTERVAL)
                continue
            self._seen.add(h)

            # 过滤
            if any(w in text for w in ["....", "sk-", "http", "【系统】"]):
                time.sleep(POLL_INTERVAL)
                continue

            # OCR
            name, content = self._find_side(text)
            if not name:
                time.sleep(POLL_INTERVAL)
                continue

            print(f"[📩] {name}: {content}")

            # 去重：跳过自己刚发的消息
            if any(SequenceMatcher(None, content, s).ratio() > 0.6 for s in self._sent[-5:]):
                print(f"  ↳ 这是自己说的，跳过")
                time.sleep(POLL_INTERVAL)
                continue

            # ASI 收集模式：在等回复后的反馈
            if self._asi_collecting and name == self.asi._current_target:
                sig = self.asi.evaluate_followup(content)
                self._asi_signals.append(sig)
                if sig["negative"] > 0 or sig["repair"] > 0:
                    asi = self.asi.finalize_and_get_asi(self._asi_signals)
                    print(f"  [ASI] 检测到负反馈 → ASI={asi:.0f}")
                    self._asi_collecting = False

            # 更新画像 & 学习
            self.profiles.update_message(name, content)
            self.learner.observe(content)

            # 加入消息队列
            self.heart.add_message(name, content)

            # ── 叫了77bot → 立即触发（跳过阈值）──
            force = False
            if is_calling_bot(content):
                force = True
                print(f"  ⚡ 叫了77bot → 跳过阈值")

            # 检查触发
            if force:
                self._process_pending(force=True)
            else:
                should, reason = self.heart.should_trigger()
                if should:
                    print(f"\n⚡ {reason}")
                    self._process_pending()
                else:
                    threshold = self.heart.get_trigger_threshold()
                    count = len(self.heart.pending)
                    print(f"  ⏳ 等待触发: {count}/{threshold} ({reason})")

            # 如果计时器到了，ASI 结算
            if self._asi_collecting and self._asi_signals:
                sigs = self._asi_signals
                if time.time() - self.heart.last_message_ts > 30:
                    asi = self.asi.finalize_and_get_asi(sigs)
                    print(f"  [ASI] 超时结算 → ASI={asi:.0f}")
                    self._asi_collecting = False

            # ASI 自动调频
            if ASI_ENABLED:
                adjust, new_freq, reason = self.asi.should_adjust_frequency()
                if adjust:
                    TALK_FREQUENCY = new_freq
                    print(f"  [ASI调频] {reason}")

            # 保存
            self.profiles.save(name)
            self.learner.save()

            time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    SkyAIChatBot().run_loop()
