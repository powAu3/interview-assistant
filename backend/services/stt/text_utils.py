"""STT text processing: vocabulary banks, normalization, ASR question classification."""

import logging
import re
from typing import Optional, Literal

# 组题裁剪告警走 interview 通道（text_utils 本身无状态，仅观测用）
_log = logging.getLogger("interview")

# ---------------------------------------------------------------------------
# Vocabulary banks – used for initial_prompt and post-processing corrections
# ---------------------------------------------------------------------------

TECH_VOCAB = {
    "通用": (
        # AI/RAG/Agent 域高频词放最前：build_tech_hotwords 按 400 字符截断，
        # 排后面会被截掉（2026-08-30 ~ 11-03 日志里 IG→RAG、log graph→LangGraph 等
        # 系列误听全靠热词偏置修复）
        "Agent RAG GraphRAG LangGraph BM25 metadata Milvus MRR vLLM SGLang Ollama "
        "ReAct badcase MCP prompt "
        "API Redis MySQL PostgreSQL MongoDB Nginx Docker Kubernetes HTTP HTTPS "
        "WebSocket TCP UDP JSON XML YAML REST GraphQL gRPC OAuth JWT "
        "Linux macOS Windows Git GitHub CI CD DevOps microservice "
        "CPU GPU 内存 缓存 数据库 消息队列 负载均衡 分布式 高并发 高可用 "
        "SQL pipeline timeout retry QPS TPS SLA SDK "
        "RAG LLM Prompt Token Embedding 向量数据库 "
        "微调 LoRA FunctionCall Rerank 幻觉 大模型 智能体 Dify"
    ),
    "Python": (
        "Python Django Flask FastAPI SQLAlchemy Celery asyncio await async "
        "pip venv conda NumPy Pandas PyTorch TensorFlow Pydantic uvicorn "
        "GIL 装饰器 生成器 协程 元类 描述符 上下文管理器 列表推导式"
    ),
    "Java": (
        "Java Spring SpringBoot MyBatis Maven Gradle JVM JDK JRE "
        "HashMap ConcurrentHashMap ArrayList LinkedList ThreadPool "
        "synchronized volatile AOP IOC Bean Tomcat Netty Dubbo "
        "垃圾回收 类加载 字节码 反射 注解 泛型 多线程 线程池"
    ),
    "JavaScript": (
        "JavaScript TypeScript React Vue Angular Next Nuxt Node Express "
        "npm Webpack Vite ESLint Babel Promise async await fetch "
        "DOM 闭包 原型链 事件循环 虚拟DOM Hooks 组件 状态管理 Zustand Redux"
    ),
    "Go": (
        "Go Golang goroutine channel select defer interface struct "
        "sync Mutex WaitGroup context net/http gin gorm protobuf "
        "GC 内存逃逸 并发 协程调度 GOMAXPROCS"
    ),
    "C++": (
        "C++ STL vector map unordered_map shared_ptr unique_ptr "
        "template 多态 虚函数 析构函数 RAII 智能指针 内存管理 指针 引用 "
        "move semantics lambda constexpr"
    ),
    "后端开发": (
        "Redis ZSET SET HASH LIST HyperLogLog 布隆过滤器 "
        "主从复制 哨兵 集群 持久化 RDB AOF 缓存穿透 缓存雪崩 缓存击穿 "
        "MySQL 索引 B+树 事务 MVCC 锁 死锁 分库分表 读写分离 binlog "
        "Kafka RabbitMQ RocketMQ Elasticsearch Zookeeper etcd "
        "限流 熔断 降级 幂等 分布式锁 分布式事务 CAP BASE Raft Paxos"
    ),
    "前端开发": (
        "HTML CSS Flexbox Grid BFC 回流 重绘 浏览器渲染 "
        "跨域 CORS JSONP Cookie Session LocalStorage "
        "Webpack Vite HMR Tree Shaking 代码分割 懒加载 SSR SSG"
    ),
    "算法工程师": (
        "Transformer BERT GPT LLM CNN RNN LSTM GAN Diffusion "
        "梯度下降 反向传播 损失函数 学习率 正则化 Dropout BatchNorm "
        "PyTorch TensorFlow ONNX CUDA 推理 训练 微调 量化 蒸馏 LoRA PEFT "
        "Agent RAG LangGraph embedding 向量数据库 裁判员模型 基座模型 "
        "评测 评估 benchmark "
        "MCP Playwright "
        "Shopee 虾皮 "
        "大疆 卓驭 自动驾驶 车载 "
    ),
    "测试开发": (
        "Selenium Playwright Pytest JMeter 接口测试 性能测试 "
        "自动化测试 持续集成 Mock 断言 测试用例 覆盖率 回归测试 "
        "Allure Jenkins SonarQube"
    ),
    "数据开发": (
        "Spark Flink Hadoop Hive HBase Presto Airflow "
        "ETL 数据仓库 数据湖 ODS DWD DWS ADS 维度建模 "
        "Parquet ORC Avro Kafka ClickHouse Doris Impala"
    ),
}

TERM_CORRECTIONS = {
    r"(?i)radex|reddis|redist": "Redis",
    r"(?i)(?<![a-zA-Z])sequel(?![a-zA-Z])|sequles?|sequals?": "SQL",
    r"(?i)py\s*p+line|pypline|pipe\s*line": "pipeline",
    r"(?i)time\s*out": "timeout",
    r"(?i)(?<![a-zA-Z])C\s*SET(?![a-zA-Z])": "ZSET",
    r"(?i)my\s*sequel": "MySQL",
    r"(?i)post\s*gre": "PostgreSQL",
    r"(?i)dacker|docker\s*r": "Docker",
    r"(?i)kubernetes|k\s*8\s*s": "Kubernetes",
    r"(?i)(?<![a-zA-Z])g\s*i\s*l(?![a-zA-Z])": "GIL",
    r"(?i)fast\s*a\s*p\s*i": "FastAPI",
    r"(?i)web\s*socket": "WebSocket",
    r"(?i)spring\s*boot": "SpringBoot",
    r"(?i)my\s*batis": "MyBatis",
    r"(?i)mongo\s*d\s*b": "MongoDB",
    r"(?i)rabbit\s*m\s*q": "RabbitMQ",
    r"(?i)elastic\s*search": "Elasticsearch",
    r"(?i)ngin\s*x|engine\s*x": "Nginx",
    r"(?i)pie\s*test|pie\s*tests": "Pytest",
    r"(?i)pie\s*torch": "PyTorch",
    r"(?i)tensor\s*flow": "TensorFlow",
    r"(?i)git\s*hub": "GitHub",
    r"(?i)go\s*lang": "Golang",
    r"(?i)zookeeper": "Zookeeper",
    r"(?i)click\s*house": "ClickHouse",
    r"(?i)kafka": "Kafka",
    r"(?i)(?<![a-zA-Z])z\s*set(?![a-zA-Z])": "ZSET",
    r"(?i)sort(?:ed)?\s*set": "Sorted Set",
    r"(?i)spring\s*cloud": "Spring Cloud",
    r"(?i)concurrent\s*hash\s*map": "ConcurrentHashMap",
    r"(?i)hash\s*map": "HashMap",
    r"(?i)thread\s*pool": "ThreadPool",
    r"(?i)dead\s*lock": "deadlock",
    r"(?i)k\s*eight\s*s|kates|k8s": "Kubernetes",
    r"(?i)(?<![a-zA-Z])mq(?![a-zA-Z])": "MQ",
    r"(?i)my\s*sql": "MySQL",
    r"(?i)(?<![a-zA-Z])circle(?![a-zA-Z])": "SQL",
    r"(?i)Rose(?=和\s*Skills|和\s*skills)": "rules",
    r"(?i)Rose\s*和\s*SQL(?=的区别)": "rules和Skills",
    r"(?i)如\s*Redis\s*和\s*SQL\s*的区别.{0,4}什么": "rules和Skills的区别是什么",
    r"(?i)如\s*Redis\s*[、,，和]\s*ZSET\s*的区别是什么": "rules和Skills的区别是什么",
    r"(?i)SQL\s*所以失效": "SQL 索引失效",
    r"(?i)(?<![a-zA-Z])setcode(?![a-zA-Z])": "SQL code",
    r"(?i)SekoAI": "SQL AI",
    r"(?i)SQLAI(?![A-Za-z])": "SQL AI",
    r"下皮|下屏|下期|沙皮|夏皮": "虾皮",
    r"(?i)(?<![a-z])a\s*阵|阿阵": "Agent",
    r"自动词史|自动价史|自动价是|自动价值": "自动驾驶",
    r"简率|减力": "简历",
    r"纳机回收|拿去回收": "垃圾回收",
    r"类诊陷漏|类诊泄漏": "内存泄漏",
    r"偶尔M": "OOM",
    r"财与": "参与",
    r"平衫|平侧|平测|频测|评课|平分": "评测",
    r"材料圆模型": "裁判员模型",
    r"机座模型": "基座模型",
    r"侧开": "测开",
    r"新脑": "新老",
    r"选心": "选型",
    r"(?<![a-zA-Z])AZNT(?![a-zA-Z])": "Agent",
    r"(?<![a-zA-Z])R\s*N\s*A\s*G(?![a-zA-Z])": "RAG",
    r"大家的车载": "大疆的车载",
    r"大家是它的": "大疆是它的",
    r"大家控股": "大疆控股",
    r"街单": "接单",
    r"路件": "路径",
    r"购件": "构建",
    r"体校": "提效",
    r"用力(?!气|量|心|来|劲)": "用例",
    r"说1[。.]下": "说一下",
    r"介绍1[。.]下": "介绍一下",
    r"解释1[。.]下": "解释一下",
    r"展开讲1[。.]下": "展开讲一下",
    r"举个例子[!！]1": "举个例子",
    r"结合效果母": "结合项目",
    r"那准备的验重": "那怎么验证",
}

INTERVIEW_TERM_CORRECTIONS = {
    r"(?i)(?<![a-zA-Z])child(?![a-zA-Z])": "pipeline",
    r"(?i)色吧": "server",
    # 以下为 2026-08-30 ~ 11-03 全量日志（豆包面试官声道为主）归纳的确定性误听，
    # 仅收"误听词本身不是正常词汇"的映射；歧义真词（电话/原则/迷思等）只进提示词还原表。
    # 否定断言：不再把裸「单车」全局映射成「单测」。原先只靠 (?!调度|系统|出行|投放)
    # 挡了几个后缀，但自动驾驶/出行域的真词远不止这些——「单车智能的感知方案」
    # 「单车成本」「单车毛利」「单车事故」全部被改成「单测…」，而候选人声道走的是
    # 同一张表，等于篡改原话。歧义真词一律不做替换，只保留两类确定形态：
    #   1) 误听产物本身不成词（单侧/单撤）；
    #   2) 「单车 + 单测专属搭配」（用例/覆盖/脚本/代码）这一窄上下文。
    #   3) 裸「单车」仍要纠正：真实面试里「这个和单车是不是不太一样」就是「单测」的误听。
    #      所以改成「排除自动驾驶语境」的宽规则——只要不接这些词，就按误听纠正。
    # 否定断言：单测专属搭配前面也不认「共享/电」——「共享单车代码」「电单车」都是真词
    # （Python 的 lookbehind 要求定宽，两个前缀必须拆成两条否认）。
    r"单侧|单撤|(?<!共享)单车(?=用例|覆盖|脚本|代码)|"
    r"(?<!共享)(?<!电)单车(?!智能|成本|毛利|事故|模型|价格|调度|系统|出行|投放|行业|领域|的|道)": "单测",
    # 否定断言：「百合网」「百合花」是真词（百合网是知名站点），只改其它语境的误听。
    r"百合(?!网|花)": "白盒",
    r"背车|备彻": "被测",
    # 补「构」：评测机构/评测架构是高频真词。「评测机构怎么定标准」原被改成
    # 「评测集构怎么定标准」，所以后缀排除表必须含「构」。
    r"评测机(?!制|器|型|房|构)|评测级(?!别)|评论节|评测词": "评测集",
    r"财达率|财难率": "采纳率",
    r"下减锁": "间隙锁",
    r"缓存穿拖": "缓存穿透",
    r"(?<![转切置换轮交])换读": "幻读",
    r"迭带": "迭代",
    r"五叉叉": "5xx",
    r"死熊": "死循环",
    r"根英": "根因",
    r"(?i)KscoreCase": "badcase",
    # 否定断言：「哈西站」「哈西区」是哈尔滨的真实地名，不能当 hash 的误听改掉
    # （「哈西站」曾被改成「hash站」）。
    r"哈西(?!站|区|新区)": "hash",
    # 否定断言：前接量词/指示词时是正常量词短语（「一串可以装十个」「这串可以」），
    # 只有「chunk 可以」误听成「串可以」的形态才改；顺手把「子串可以」也排除。
    # 「以」要跟着一起吃掉：只替换「串可」会把「串可以存到」拼成「chunk以存到」。
    r"(?<![符字线节一每两几数整这那单子])串可以": "chunk可以",
    r"(?<![符字线节一每两几数整这那单子])串可": "chunk",
    r"产酷": "查库",
    r"残处": "参数",
    r"蛋码|带马": "代码",
    r"加的期盒": "Java 集合",
    r"(?i)ATTPS": "HTTPS",
    r"墨西米": "MCP",
    r"(?i)primote": "prompt",
    r"(?i)my\s*data(?=过滤)": "metadata",
    r"稿位|赶位": "岗位",
    r"试识": "实习",
    r"检例": "简历",
    # 否定断言：「橡皮擦/橡皮筋/橡皮泥」是日常真词，原规则把「橡皮擦」改成
    # 「虾皮擦」。只拦不带这些后缀的「橡皮」误听（Shopee→橡皮），
    # 「下皮/沙皮→虾皮」那条独立规则不受影响。
    r"橡皮(?!擦|筋|泥)": "虾皮",
    r"座域": "卓越",
    r"联火": "雷火",
    r"网医": "网易",
    r"穆西|木兮|沐夕": "沐曦",
    r"江伯龙": "江波龙",
    # 否定断言：「房子的原主」是正常表达（「的+原主」几乎不可能指 tuple）,
    # 只在元组语境的搭配里改（「原主和列表的区别」「原主是不可变类型」）。
    r"(?<!的)原主(?=和|跟|与|、|是不可变|不可变|类型|结构)": "元组",
}

# ---------------------------------------------------------------------------
# Traditional-to-Simplified Chinese converter
# ---------------------------------------------------------------------------

_t2s_converter = None


def _get_t2s_converter():
    global _t2s_converter
    if _t2s_converter is None:
        try:
            import opencc
            _t2s_converter = opencc.OpenCC("t2s")
        except ImportError:
            _t2s_converter = False
    return _t2s_converter


# ---------------------------------------------------------------------------
# CJK slow-speech punctuation normalization
# ---------------------------------------------------------------------------

_CJK = r"\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff"

_PAT_CJK_COMMA_FW = re.compile(rf"([{_CJK}])，([{_CJK}])")
_PAT_CJK_COMMA_ASCII = re.compile(rf"([{_CJK}]),([{_CJK}])")
_PAT_CJK_PERIOD_FW = re.compile(rf"([{_CJK}])。([{_CJK}])")
_PAT_CJK_PERIOD_ASCII = re.compile(rf"([{_CJK}])\.([{_CJK}])")
_PAT_CJK_PUNCT_SHORT_FOLLOWUP = re.compile(rf"([{_CJK}])[，,。\.]([0-9A-Za-z{_CJK}]{{1,3}})([{_CJK}])")
_PAT_ENG_PERIOD_ENG = re.compile(r"([A-Za-z])。([A-Za-z])")
_PAT_ENG_COMMA_ENG = re.compile(r"([A-Za-z])[，,]([A-Za-z])")
_PAT_DIGIT_PERIOD_DIGIT = re.compile(r"(\d)。(\d)")
_PAT_CJK_PERIOD_ENG = re.compile(rf"([{_CJK}])。([A-Za-z])")
_PAT_ENG_PERIOD_CJK = re.compile(rf"([A-Za-z])。([{_CJK}])")


def _normalize_slow_speech_intraword_punct(text: str) -> str:
    """Remove erroneous intra-word punctuation from slow-speech ASR output.

    仅用于 whisper/generic 等无标点恢复的引擎（strip_slow_speech_punct=True）。
    FunASR/豆包自带标点恢复（ct-punc/ITN），必须整体跳过本函数——2026-11-03 面试
    实测本函数会把 ct-punc 恢复的正常句读全部删光（逗号后跟 1-3 字即命中 short_followup），
    导致全场转写零标点、无问号路径失效而漏题。问号 ？ 不在合并模式里，whisper 路径的
    问句检测不受影响。
    """
    if not text:
        return text

    def count_adjacent_cjk_punct(s: str) -> int:
        n = len(_PAT_CJK_COMMA_FW.findall(s)) + len(_PAT_CJK_COMMA_ASCII.findall(s))
        n += len(_PAT_CJK_PERIOD_FW.findall(s)) + len(_PAT_CJK_PERIOD_ASCII.findall(s))
        n += len(_PAT_CJK_PUNCT_SHORT_FOLLOWUP.findall(s))
        return n

    def cjk_len(s: str) -> int:
        return len(re.findall(rf"[{_CJK}]", s))

    adj = count_adjacent_cjk_punct(text)
    n_cjk = cjk_len(text)
    short_followup = bool(_PAT_CJK_PUNCT_SHORT_FOLLOWUP.search(text))
    should_merge_all = adj >= 2
    should_merge_short = adj == 1 and n_cjk <= 3
    if not (should_merge_all or should_merge_short or short_followup):
        return text

    t = text
    prev = None
    while prev != t:
        prev = t
        t = _PAT_CJK_COMMA_FW.sub(r"\1\2", t)
        t = _PAT_CJK_COMMA_ASCII.sub(r"\1\2", t)
        t = _PAT_CJK_PERIOD_FW.sub(r"\1\2", t)
        t = _PAT_CJK_PERIOD_ASCII.sub(r"\1\2", t)
        t = _PAT_CJK_PUNCT_SHORT_FOLLOWUP.sub(r"\1\2\3", t)
        t = _PAT_ENG_PERIOD_ENG.sub(r"\1\2", t)
        t = _PAT_ENG_COMMA_ENG.sub(r"\1\2", t)
        t = _PAT_DIGIT_PERIOD_DIGIT.sub(r"\1\2", t)
        t = _PAT_CJK_PERIOD_ENG.sub(r"\1\2", t)
        t = _PAT_ENG_PERIOD_CJK.sub(r"\1\2", t)
    return t


_normalize_slow_speech_commas = _normalize_slow_speech_intraword_punct


_REPEAT_CHAR = re.compile(r"([\u4e00-\u9fffA-Za-z,，.。!?？！])\1{4,}")
_REPEAT_PHRASE = re.compile(r"(.{2,8}?)\1{3,}")


def _strip_feedback_loop(text: str) -> str:
    t = _REPEAT_CHAR.sub("", text)
    prev = None
    while prev != t:
        prev = t
        t = _REPEAT_PHRASE.sub(r"\1", t)
    return t.strip()


def _postprocess(text: str, context: str = "", strip_slow_speech_punct: bool = True) -> str:
    """Apply term corrections, t2s conversion, slow-speech normalization, and feedback-loop filter.

    strip_slow_speech_punct=False 供自带标点恢复的引擎（FunASR ct-punc、豆包 ITN）使用，
    避免任何标点归一化误伤其恢复出来的句读。
    """
    text = _strip_feedback_loop(text)
    converter = _get_t2s_converter()
    if converter and converter is not False:
        text = converter.convert(text)
    for pattern, replacement in TERM_CORRECTIONS.items():
        text = re.sub(pattern, replacement, text)
    if context == "interview":
        for pattern, replacement in INTERVIEW_TERM_CORRECTIONS.items():
            text = re.sub(pattern, replacement, text)
    if strip_slow_speech_punct:
        text = _normalize_slow_speech_intraword_punct(text)
    return text.strip()


_TERMINAL_PUNCT_RE = re.compile(r"[。．!！?？;；….]$")


def ends_with_terminal_punct(text: str) -> bool:
    """判断 ASR 片段是否以终止标点收尾（用于未完句持有，避免一句话被拆成两问）。"""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_TERMINAL_PUNCT_RE.search(t))


# 强疑问语气词：句末出现即可当问号用（「你做过吗」「你的优势呢」）
_TAIL_QUESTION_RE = re.compile(r"(?:吗|呢)$")

# 句末语气词（含陈述用的 吧/么）：句末出现只说明「话已说完」，不等于「在提问」。
# 这两个判断原先混用同一个正则，才会把「就这样吧。」判成 closed。
_TAIL_PARTICLE_END_RE = re.compile(r"(?:吗|呢|吧|么)$")

# 句末语气词 吧/么 的疑问资格不同：
#   么 —— 就是疑问语气词（「你能行么」「就这样么」），只有 什么/怎么/这么/那么/
#         多么/要么 这类构词尾巴才不算（不排除的话「没什么」恒成题）；
#   吧 —— 绝大多数是陈述收尾（「就这样吧。」「我们今天就先这样吧。」），
#         只有末分句里另有疑问词时才算问句。
# 否定断言：不能把 吧/么 一刀切当问号，也不能一刀切当陈述——「你能行么」曾被
# 判成陈述丢掉，而「……最后还是选了稳妥的那一种吧」会被整句前文的疑问词顶成问句。
_TAIL_BAR_PARTICLE_RE = re.compile(r"吧$")
_MO_NON_PARTICLE_RE = re.compile(r"(?:什么|这么|那么|多么|要么|怎么)$")
_WH_WORD_RE = re.compile(
    # 「没什么」里的「什么」是否定短语的一部分，不是疑问词
    r"(?:(?<!没)什么|怎么|怎样|如何|为什么|为何|哪(?:个|些|里|儿|种|家|部分)|"
    r"多少|多久|多大|是否|是不是|有没有|能不能|可不可以|对不对|好不好)"
)


def _has_tail_question_signal(text: str) -> bool:
    """句末语气词能否构成疑问信号（吧 需与末分句的疑问词共现，么 本身即疑问）。"""
    t = (text or "").strip().rstrip("，,。.!！?？;；:：、… ")
    if not t:
        return False
    if _TAIL_QUESTION_RE.search(t):
        return True
    if t.endswith("么"):
        return not _MO_NON_PARTICLE_RE.search(t)
    if not _TAIL_BAR_PARTICLE_RE.search(t):
        return False
    # 只看末分句：前文的疑问词不能把结尾的陈述拖成问句
    # （「我们比较了几套方案，最后还是选了稳妥的那一种吧」曾被整句判成提问）。
    return bool(_WH_WORD_RE.search(_last_clause(t)[:-1]))


# 闭合判定专用的「强疑问信号」：不能用 _QUESTION_CUE 的宽 cue——那里的裸
# 「说 / 对比 / 哪X」在陈述句里高频出现（「就是说标准的格式。」「没有对比过。」
# 都会被判成提问），只适合做候选召回，不能作为「闭合即提交」的闸门。
_STRICT_QUESTION_RE = re.compile(
    r"(?:"
    # 「没什么」里的「什么」是否定短语的一部分，不是疑问词（否则「没什么。」恒成题）。
    r"(?<!没)什么|怎么|怎样|如何|为什么|为何|"
    r"哪(?:个|些|里|儿|种|部分|块|家|几|方面)|"
    r"是不是|有没有|能不能|可不可以|是否|"
    # 量词必须带边界：「十几个版本」「好几种方案」是陈述，不是提问。
    # 之前「几个」直接命中子串，长独白里「十几个版本在流转」被整段判成问句成题。
    r"(?<![十好几多那这])几(?:个|种|次|条|层)|"
    r"(?<!没)(?<!差不)多少(?!有点)|多久|多大|"
    r"请问|我想了解|想了解|"
    # 否定断言：「你介绍的」「你说的」是定语从句，不是祈使句——「你介绍的那个方案
    # 我们后来没有采用。」曾被判 closed。所以「你+动词」必须带「一下/下」，
    # 或位于分句首且动词后不接「的」；「觉得/认为」保留裸形态（「你觉得呢」）。
    r"你(?:给我)?(?:觉得|认为)|"
    r"你(?:给我)?(?:讲|说|聊|介绍|解释|分析|设计|实现|排查|优化|对比|总结)(?:一下|下)|"
    r"(?:^|[，,。；;])\s*你(?:给我)?(?:讲|说|聊|介绍|解释|分析|设计|实现|排查|优化|对比|总结)(?!的)|"
    r"谈谈|展开讲讲|详细说说|举个例子|"
    r"(?:^|[，,。；;])\s*请(?:介绍|说|讲|聊|解释|分析|设计|实现|排查|优化|对比|总结)(?:一下|下)"
    r")",
    re.IGNORECASE,
)

# 祈使式提问：面试官最常用的问法，往往既没有疑问词也没有问号。
# 实测（两场真实面试 85 条已成题句子）：`你可以先简单做个自我介绍`、
# `OK，你可以简单介绍一下你的，先简单介绍一下工作职责`、`说说你的项目` 之前
# 全被判成 statement → 整题静默丢弃。第一题就是自我介绍，这个漏不起。
_IMPERATIVE_ASK_RE = re.compile(
    r"(?:"
    r"(?:你|您|请|麻烦)(?:可以|能|能够|可不可以)?"
    r"(?:先|再|简单|具体|详细|大致|大概|稍微|一起|帮我){0,3}?"
    r"(?:做|来)?(?:个|一个)?"
    # 否定断言：动词后紧跟「的」是定语从句（「你介绍的那个方案」「你说的那个点」），
    # 不是请求，必须排除，否则陈述句一路 promote 成题。
    r"(?:自我介绍|介绍|说|讲|聊|谈|分享|描述|解释|说明|展示|演示)(?!的)"
    r"|(?:说说|讲讲|聊聊|谈谈|说一说|讲一讲|聊一聊|介绍介绍)"
    r"|(?:介绍|描述|解释|说明|分享|展开|分析|对比)(?:一下|下)"
    # 「请花 1 分钟左右时间进行自我介绍」这类播报式请求
    r"|请[^。！？]{0,10}(?:自我介绍|介绍|描述|说明|分享|讲讲|说说)"
    r")"
)

# 选择问：`是 A 还是 B` / `还是说 ...`。中文里极高频，且没有任何疑问词。
_CHOICE_ASK_RE = re.compile(
    r"(?:"
    r"还是说|"
    r"是[^。！？]{0,18}还是|"
    r"[，,、]\s*还是"
    r")"
)

# 英文提问：`What is one thing you really want to achieve`（英文面常见，无问号）
_EN_QUESTION_RE = re.compile(
    r"(?:^|[，,。；;]\s*)(?:what|how|why|when|where|which|who|whose|can you|could you|"
    r"would you|do you|did you|have you|are you|is it|tell me about|walk me through|"
    r"describe|explain)\b",
    re.IGNORECASE,
)

# 陈述句否决：这些形状里带了疑问词，但说话人不是在提问。
# 实测误升：`这个我也没想明白该怎么优化。` `我是这么理解如何做缓存设计的。`
# `候选人能不能扛住压力是我们很看重的。` —— 全部被判 closed 直接成题。
_DECLARATIVE_OVERRIDE_RE = re.compile(
    r"(?:"
    r"我(?:也|其实|根本|确实|只是|就)?(?:没|不|没有)[^，。！？]{0,12}(?:什么|怎么|如何|为什么|哪)"
    r"|我(?:也|都)?(?:没|不|不太|没有)(?:想明白|确定|清楚|知道|懂|记得|太懂|好说)"
    # 注意负向后视：「你自我介绍一下」里的「我」不是第一人称主语
    r"|(?<!自)我(?:们)?(?:先|来|也|再|简单|具体|大概|顺带)*(?:做|来)?(?:个|一个)?(?:介绍|说|讲|聊|补充|解释|说明)一下"
    r"|(?:也|都|其实)?(?:没|不)什么(?:大不了|特别|关系|问题|用|好|难)"
    r"|我是这么(?:理解|想|看|做|认为)"
    r"|所以我才问你"
    # 量词封顶 {2,40}：裸 {2,} 在长独白上是 O(n²) 的回溯（两段无界 .{2,} 夹一个
    # 候选词，每个起点都要试到句尾），实时链路上会被一句话拖慢。
    r"|(?:能不能|是不是|会不会|有没有|可不可以)[^，。！？]{2,40}(?:是|属于|算)[^，。！？]{2,40}的$"
    r"|(?:很|挺|比较|特别)(?:看重|在意|关心|关注)[^，。！？]{0,14}(?:能不能|是不是|有没有)"
    r")"
)


# 面试官口语提问惯用语：整句没有任何疑问词，只靠这些短语引出题目。
# 「嗯，那我问一下你，虾皮的工作。」「我问一下你的实习经历吧。」
# 2026-11-09 实测：这类句子被判成陈述后，在 max_voice / not_viable 两条路径上被静默丢弃。
_ASK_PHRASE_CUE = re.compile(
    r"(?:问一下|问下|问一问|我问你|想听听|说说看|讲讲看|聊聊看|"
    # 否定断言：裸「你那边/你这边」不是提问标记——「你那边的情况我大概了解了。」
    # 「你那边我们下周再同步。」都是陈述。必须收尾带疑问语气词/疑问短语才算
    # （句末问号由调用方在前面单独判掉，这里不重复管）。
    r"(?:你|您|你们)(?:那边|这边)[^，。！？]{0,20}(?:吗|呢|怎么样|如何|什么情况|啥情况)$"
    r")"
)


def _has_question_cue(normalized: str) -> bool:
    """统一的问句信号判定（不含问号，问号由调用方先判）。"""
    return bool(
        _STRICT_QUESTION_RE.search(normalized)
        or _has_tail_question_signal(normalized)
        or _IMPERATIVE_ASK_RE.search(normalized)
        or _CHOICE_ASK_RE.search(normalized)
        or _EN_QUESTION_RE.search(normalized)
        or _ASK_PHRASE_CUE.search(normalized)
    )


# 句首自述：面试官/候选人说「我先简单介绍一下我们团队」是在自述，不是提问。
# 只看句首是因为句中的「介绍一下」多半是要求对方介绍（祈使式提问）。
_SELF_INTRO_HEAD_RE = re.compile(
    r"^(?:那|好|行|呃|嗯|OK)?\s*(?<!自)我(?:们)?(?:先|来|也|再|简单|具体|大概|顺带)*(?:做|来)?"
    r"(?:个|一个)?(?:介绍|说|讲|聊|补充|解释|说明)一下"
)


_COMMA_SPLIT_RE = re.compile(r"[，,。！？；;…]")


def _last_clause(normalized: str) -> str:
    """取最后一个逗号/句号切出的分句。"""
    parts = [c.strip() for c in _COMMA_SPLIT_RE.split(normalized) if c.strip()]
    return parts[-1] if parts else normalized


def _is_declarative_statement(normalized: str) -> bool:
    """陈述句否决：带疑问词但明确不是提问的形状。

    只看**最后一个分句**：整段匹配会把「我先说一下背景，……，你会从哪下手」
    这种长引导句判成陈述，反而把真问题丢掉（实测两条 max_voice 用例回归）。
    """
    # 只看末分句的尾部 20 字：分句被 join 起来时可能没有标点，
    # 「我先讲一下这个项目的背景那你觉得这套方案能不能扛住」前半句的
    # 自述会让整段被判成陈述，把真问题丢掉。
    if _DECLARATIVE_OVERRIDE_RE.search(_last_clause(normalized)[-20:]):
        return True
    # 句首自述（「我先简单介绍一下我们团队」）只有末句确实不是在提问时才算陈述，
    # 否则「我先讲一下背景……你会从哪下手」这种长引导句会把真问题一起吞掉。
    return bool(
        _SELF_INTRO_HEAD_RE.match(normalized)
        and not _has_question_cue(_last_clause(normalized))
    )


# 设备唤醒/语音指令类误识别：面试场景里是纯噪声，不能拼进问题文本。
_ASR_NOISE_RE = re.compile(
    r"(?:小爱同学|天猫精灵|小度小度|嘿\s*siri|hey\s*siri|导航去|播放音乐|打开空调|关灯)",
    re.IGNORECASE,
)


def is_asr_noise_text(text: str) -> bool:
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return True
    return bool(_ASR_NOISE_RE.search(normalized))


# ---------------------------------------------------------------------------
# 整段乱码：低信噪比录音上的 ASR 幻觉
# ---------------------------------------------------------------------------

# 乱码最可靠的三类指纹：
#   1) 英文虚词成串（"The the dthe 我个我这r"）；
#   2) 纯拉丁碎片（"Galaxy xxxay YYYY"）；
#   3) 字符高度重复（"这这这这这""一一一一"）。
# 2026-11-20 那场 loopback 电平只有 -34dBFS、VAD 阈值正好压在噪声底上，
# 79 轮里有 11 轮是这种段，全部走到 LLM 换回"在听呢"或把上一题重答一遍。
_ASR_EN_STOPWORD = re.compile(
    r"(?<![A-Za-z])(?:the|this|that|these|those|and|of|is|are|was|were|you|your|i|to|it|"
    r"does|not|in|on|for|yeah|oh|uh|um)(?![A-Za-z])",
    re.IGNORECASE,
)
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z]+")
_VOWEL_RE = re.compile(r"[aeiouyAEIOUY]")
_REPEAT3_RE = re.compile(r"(.)\1\1")
_GARBAGE_STRIP_RE = re.compile(r"[\s，。、？！,.?!;；:：\"'“”‘’（）()\[\]—~～…-]")
# 放行信号：有明确提问形状的一律不当乱码。刻意不含「有没有 / 是不是」——
# 「没有没有」这种口语重复会跨词命中，实测会把 3 条该拦的乱码全放过去。
_GARBAGE_QUESTION_SHAPE_RE = re.compile(
    r"[？?]|吗|呢|什么|怎么|如何|为什么|哪|多少|几点|讲一下|说一下|介绍一下|"
    r"(?<![A-Za-z])(?:what|how|why|when|where|which|who|can|could|would|"
    r"do|does|did|is|are)(?![A-Za-z])",
    re.IGNORECASE,
)


def _is_latin_noise_token(token: str) -> bool:
    """单个拉丁字母串是否不像真英文单词（ASR 在噪声上吐出来的碎片）。"""
    if len(token) > 16:
        return True
    if len(token) < 3:
        return False
    # 三连重复是硬指纹（"xxxx""SSSS""UUU"），大小写通吃。
    if _REPEAT3_RE.search(token):
        return True
    # 全大写一律当缩写/型号放过：TCP / MCP / UTP / NVME / QPS 全都没有元音，
    # 按「无元音=碎片」判会把「让一下，UTP、BHTTVS 的区别」这种真技术题整条吞掉
    # （实测历史题库里 2 条缩写密集的真问题就是这么被误杀的）。
    if token.isupper():
        return False
    # 小写且无元音：真英文单词几乎不会这样（"xxxay""dthe""rrrr" 是典型输出）。
    # 用 y 也算元音，避免把 "rhythm""myth" 这类误判。
    return not _VOWEL_RE.search(token)


def _latin_noise_ratio(raw: str) -> tuple[int, float]:
    """返回（拉丁词数, 其中像噪声的占比）。"""
    tokens = _LATIN_TOKEN_RE.findall(raw or "")
    if len(tokens) < 2:
        return len(tokens), 0.0
    bad = sum(1 for token in tokens if _is_latin_noise_token(token))
    return len(tokens), bad / len(tokens)


def looks_like_asr_garbage(text: str) -> bool:
    """整段文本是否像低信噪比下的 ASR 幻觉（而不是面试官说的半句话）。

    只判「整段都是垃圾」：混了真问题的一律放行（"The the 的…能说一下你对智驾的
    了解吗？"）——宁可漏掉一句乱码，也不能把真题吞掉。含明确疑问形状的一律放行。

    英文必须单独判：真英文句子里 the/of/to/you 就是正常虚词，密度一点不比乱码低
    （"Tell me about a time you had a conflict with a teammate." 里有 2 个虚词），
    用中文那套「虚词成串」判据会把英语能力环节的题整条吞掉。所以纯拉丁文本只认
    「词形不像单词」（无元音 / 三连重复 / 超长），不认虚词密度。
    """
    raw = (text or "").strip()
    if not raw:
        return False
    core = _GARBAGE_STRIP_RE.sub("", raw)
    if len(core) < 6:
        return False
    if _GARBAGE_QUESTION_SHAPE_RE.search(raw):
        return False
    cjk = len(re.findall(rf"[{_CJK}]", core))
    cjk_ratio = cjk / len(core)
    if cjk == 0:
        # 纯英文（英语能力环节最常见）：只按词形判，且要有至少 1/3 的词不像单词。
        # 另一类纯英文乱码是同一个词被反复吐出（"OK,OK,OK,OK…"），
        # 用「不同词占比」兜（真句子这个比例不会低于 0.4）。
        token_count, noise_ratio = _latin_noise_ratio(raw)
        if token_count >= 3 and noise_ratio >= 1 / 3:
            return True
        words = [item.lower() for item in _LATIN_TOKEN_RE.findall(raw)]
        return len(words) >= 3 and len(set(words)) / len(words) < 0.4
    en_stop = len(_ASR_EN_STOPWORD.findall(raw))
    uniq_ratio = len(set(core)) / len(core)
    # 中英混排且拉丁占主导：词形判据同样适用（"The UYUNUUU的UY."）。
    # 词数门槛 3：两个缩写不足以说明整段是噪声（"MCP 和 skill 的区别"）。
    if cjk_ratio < 0.5:
        token_count, noise_ratio = _latin_noise_ratio(raw)
        if token_count >= 3 and noise_ratio >= 1 / 3:
            return True
    if en_stop >= 2 and cjk_ratio < 0.72 and len(core) >= 10:
        return True
    # 重复字判据随长度收紧：长句的用字天然集中（的/是/我/这），40% 会把
    # 正常的长陈述判成乱码——实测历史题库里 401 字的真问题 uniq=0.37 就被杀了。
    uniq_limit = 0.40 if len(core) <= 60 else 0.25
    return uniq_ratio < uniq_limit and cjk_ratio > 0.5 and len(core) >= 8


# ---------------------------------------------------------------------------
# 纯应答回答：LLM 对残句/噪声只会回一句「在听呢」
# ---------------------------------------------------------------------------

_ACK_ANSWER_PHRASE = (
    r"(?:在听呢|在听着|在听|听着呢|正在听|等你问题|等你的问题|等你说|"
    r"您继续说|你继续说|请继续|继续说|好的|好嘞|行|嗯+|哦+|呃+|稍等|收到|明白|了解|客气)"
)
_ACK_ANSWER_ONLY_RE = re.compile(rf"^(?:{_ACK_ANSWER_PHRASE}[，,。.！!~～、\s]*)+$")


def is_ack_only_answer(text: str) -> bool:
    """整条回答是否只是「在听呢，请继续」级应答（没有任何实质内容）。

    这类回答对面试毫无价值，落到答题卡上反而像系统在自言自语：实测用户主诉的
    「莫名其妙生成」有一半就是它。调用方据此不落库、不上屏。
    """
    core = _GARBAGE_STRIP_RE.sub("", text or "")
    # 超过 12 字基本都带了实质内容（"好的，我理解你的意思是…"），不拦。
    if not core or len(core) > 12:
        return False
    return bool(_ACK_ANSWER_ONLY_RE.match(core))


# ---------------------------------------------------------------------------
# 尾部信号：纯应答 / 续接词
# ---------------------------------------------------------------------------

# 纯应答：整句只有「哦 / 好的 / 嗯嗯 / 行」的重复组合，没有任何内容。
_ACK_ONLY_RE = re.compile(
    r"^(?:(?:哦|噢|喔|嗯|恩|啊|呃|额|诶|欸|唉|呀|哈|嘿|好|行|对|是|的|可以|没问题|"
    r"OK|Ok|ok|okay|hello|hi|谢谢|多谢|辛苦|收到)"
    r"[，,。.！!、～~\s]*)+$",
    re.IGNORECASE,
)


def is_ack_only_utterance(text: str) -> bool:
    """整句只是应答语气词（「哦，好的。」「嗯嗯，行。」）。"""
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return True
    return bool(_ACK_ONLY_RE.match(normalized))


# 续接词开头：面试官在给上一问补例子/换说法，不是新问题。
# 2026-11-18 下午场：「我们要防止哪些提示词注入攻击？」+2s 停顿+「就比如说
# 我是一个普通员工，我能不能去问老板明天在不在公司？」被判成两题，第二题
# 其实是第一题的例子。
_CONTINUATION_PREFIX_RE = re.compile(
    r"^(?:就比如|比如说|比如|举个例子|举例来说|也就是说|换句话说|我的意思是|"
    r"具体的?说|具体来讲|再比如|还有呢|另外|补充一下|我是说)"
)


def starts_with_continuation(text: str) -> bool:
    """这句话是否以「就比如说 / 换句话说」这类续接词开头。"""
    normalized = normalize_transcription_for_analysis(text).lstrip("，,、 ")
    if not normalized:
        return False
    return bool(_CONTINUATION_PREFIX_RE.match(normalized))


def looks_like_question(text: str) -> bool:
    """文本是否带疑问信号（问号 / 强疑问词 / 句末语气词）。

    用于「没有终止标点但已经被兜底结算」的场景：只有确实像问句时才成题，
    否则长独白、自我介绍这类陈述会被强制拆成一堆假问题。
    """
    raw = (text or "").strip()
    if not raw:
        return False
    if ("？" in raw) or ("?" in raw):
        return True
    normalized = normalize_transcription_for_analysis(raw)
    if not normalized:
        return False
    if _is_declarative_statement(normalized):
        return False
    return _has_question_cue(normalized)


_CLAUSE_SPLIT_RE = re.compile(r"[。！!？?；;…]")


def looks_like_question_tail(text: str) -> bool:
    """只看末尾分句是否在提问 —— 兜底结算（max_voice / force_silence）专用。

    理由：兜底结算拿到的是「说到一半被时间切断」的长文本，前文出现疑问词
    不代表结尾在提问。实例：26s 独白尾段「……同一份需求有十几个版本在流转，
    检索的时候经常召回旧版本，回答就自相矛盾。所以我们现在特别看重工程落地
    和成本之间的平衡，也希望候选人真的在真实业务约束下做过取舍。」整段被判
    成问句，凭空多出一题；只看末句就不会。
    """
    raw = (text or "").strip()
    if not raw:
        return False
    if ("？" in raw) or ("?" in raw):
        return True
    normalized = normalize_transcription_for_analysis(raw)
    if not normalized:
        return False
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(normalized) if c.strip()]
    if not clauses:
        return False
    tail = clauses[-1]
    # 末句过短（「对吧」「是么」这类残尾）时连上上一句一起看
    if len(tail) < 6 and len(clauses) > 1:
        tail = clauses[-2] + tail
    if _is_declarative_statement(tail):
        return False
    if _has_question_cue(tail):
        return True
    # 末句只是补充说明时（`QPS 不高，几十的量级`），把上一句一起看
    if len(clauses) > 1 and not _is_declarative_statement(clauses[-2]):
        return _has_question_cue(clauses[-2])
    return False


def question_closure(text: str) -> tuple[str, str]:
    """判定一段面试官话语是否已经闭合（可以成题）。

    返回 (state, reason)：
    - ("closed", "closed")：终止标点 + 疑问信号 → 可提交
    - ("statement", "statement")：终止标点但无疑问信号 → 非问题，静音确认后丢弃
    - ("incomplete", reason)：无终止标点或停在半句尾 → 继续等续句

    只回答「说完了吗 / 是不是问题」；「是否同一句」由调用方按语音时间轴判定。
    """
    raw = (text or "").strip()
    if not raw:
        return "incomplete", "empty"
    normalized = normalize_transcription_for_analysis(raw)
    if not normalized:
        return "incomplete", "empty"
    if is_interview_boilerplate_text(normalized):
        return "statement", "boilerplate"
    has_question_mark = ("？" in raw) or ("?" in raw)
    declarative = _is_declarative_statement(normalized) and not has_question_mark
    has_cue = (not declarative) and _has_question_cue(normalized)
    has_tail_question = (not declarative) and _has_tail_question_signal(normalized)
    # 终止信号只看「话说完没有」：吧/么 即使不构成疑问，也是收尾语气词，
    # 不能因为它不算问号就把整句判成 incomplete 一直等续句。
    terminal = ends_with_terminal_punct(raw) or bool(_TAIL_PARTICLE_END_RE.search(normalized))
    # 半句尾（「因为/然后/就是」）只在没有终止标点、也没有问号时才判定没说完；
    # 带句号的「就是这个。」仍按完整陈述处理，避免把正常收尾当成未完句。
    if (
        _INCOMPLETE_TAIL.search(normalized)
        and not has_question_mark
        and not ends_with_terminal_punct(raw)
    ):
        return "incomplete", "incomplete_tail"
    if not terminal:
        return "incomplete", "no_terminal"
    if has_question_mark or has_cue or has_tail_question:
        return "closed", "closed"
    return "statement", "statement"


_ASR_ANY_SENT_PUNCT_RE = re.compile(r"[，。！？；、,.!?；:]")


def looks_missing_sentence_punct(text: str, min_significant_chars: int = 20) -> bool:
    """长文本但完全没有句读标点 → 大概率标点恢复没生效（ct-punc 未挂载/失败）。"""
    t = (text or "").strip()
    if not t or _ASR_ANY_SENT_PUNCT_RE.search(t):
        return False
    return transcription_significant_len(t) >= min_significant_chars


def postprocess_interview_transcription(text: str) -> str:
    """Apply interview-context-only term corrections on top of already-postprocessed text."""
    if not text:
        return text
    for pattern, replacement in INTERVIEW_TERM_CORRECTIONS.items():
        text = re.sub(pattern, replacement, text)
    return text


def _build_initial_prompt(position: str, language: str) -> str:
    """Short demonstration prompt for Whisper (keep ~100 chars to avoid hallucination)."""
    return (
        "这是一段技术面试语音，可能中英混说且口音不标准。"
        "请优先识别技术术语英文原词，如 Redis、ZSET、Sorted Set、MySQL、Docker、Kubernetes、API。"
    )


def custom_hotwords_from_config() -> dict[str, str]:
    """读取用户在设置里配置的岗位热词（{岗位: 词串}；"通用" 键全局生效）。"""
    try:
        from core.config import get_config

        value = getattr(get_config(), "stt_hotwords", None)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _split_hotword_text(text: str) -> list[str]:
    return [w for w in re.split(r"[\s,，;；、]+", str(text or "")) if w.strip()]


def _contains_cjk(text: str) -> bool:
    return bool(re.search(rf"[{_CJK}]", text or ""))


# JD 里大量的英文虚词/通用名词，对偏置没有任何价值，只会挤掉真正的技术词
_EN_STOP = frozenset(
    """
    a an the and or of to in on at by for with from as is are was were be been being
    this that these those it its we our you your they their he she them
    job duty duties requirement requirements responsibility responsibilities
    team teams work working works good strong ability abilities experience experiences
    familiar knowledge understanding mastering plus bonus preferred nice
    have has had must should can could will would may might
    using use used include including etc related relevant based able
    position positions candidate candidates company companies business
    e.g i.e eg ie
    """.split()
)

# 英文词、型号、缩写：SPEC / PCIE / NVME / CI/CD / Kubernetes / C++ / FIO
_JD_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+#/_-]{1,19}")


def extract_jd_hotwords(
    jd: Optional[str],
    limit: int = 16,
    max_chars: int = 120,
) -> list[str]:
    """从岗位 JD 抽英文/型号词，做 ASR 热词直传（豆包 corpus.context.hotwords）。

    为什么只抽英文：中文技术词已经被 TECH_VOCAB 和用户岗位热词覆盖，而 JD 里
    真正会被 ASR 听错的是 SPEC、PCIE、NVME、RAID、Kubernetes、CI/CD 这类
    英文缩写和型号——中文模型遇到它们容易按音近字硬转。

    排序：含大写/数字/符号的词优先（缩写和型号几乎全在这一类），其余小写词
    按 JD 出现顺序补位。

    为什么只放 16 个词 / 120 字符：火山流式 ASR 的热词直传（corpus.context）
    预算是「上下文 + 热词合计 100 tokens」，**热词表和直传共用这一份额度**，
    且按传入顺序从前往后截断。JSON 骨架（{"hotwords":[{"word":...}]}）每个词
    还要多吃十几个字符，所以只取最关键的十来个缩写——直传塞满会把云端热词表
    （通用技术词）挤掉，得不偿失。实测一份硬件测试 JD 抽 14 个词、74 字符，
    JSON 展开约 284 字符 ≈ 70 tokens，给词表留了三成额度。
    """
    text = jd or ""
    if not text.strip():
        return []
    seen: set[str] = set()
    strong: list[str] = []
    weak: list[str] = []

    def _collect(raw: str) -> None:
        word = raw.strip("._-/")
        if len(word) < 2 or word.lower() in _EN_STOP:
            return
        key = word.lower()
        if key in seen:
            return
        seen.add(key)
        if (
            any(c.isupper() for c in word)
            or any(c.isdigit() for c in word)
            or any(c in "+#._-" for c in word)
        ):
            strong.append(word)
        else:
            weak.append(word)

    for m in _JD_WORD_RE.finditer(text):
        word = m.group(0).strip("._-/")
        if len(word) < 2:
            continue
        # 「SAS/SATA」「GPU/CPU」这类连写是 JD 排版省事，ASR 热词必须拆开才对得上
        # 单个读音；但「CI/CD」拆成 CI、CD 两个两字母词没有偏置价值，保留整体。
        parts = [p for p in word.split("/") if len(p) >= 3]
        if len(parts) >= 2 and "/".join(parts) == word:
            for part in parts:
                _collect(part)
        else:
            _collect(word)

    words: list[str] = []
    used = 0
    for word in strong + weak:
        if len(words) >= limit:
            break
        if used + len(word) + 1 > max_chars:
            break
        words.append(word)
        used += len(word) + 1
    return words


# 上次算过的 JD 热词：一段音频建连一次，同一场 JD 不变，不必每段重跑正则
_jd_hot_cache: tuple[str, list[str]] = ("", [])


def jd_hotwords_live() -> list[str]:
    """当前会话 JD 的热词。JD 是会话级数据，每段转写现读，改 JD 下一段即生效。"""
    global _jd_hot_cache
    try:
        from core.session import get_session

        jd = (getattr(get_session(), "job_description", "") or "").strip()
    except Exception:  # noqa: BLE001 - 读不到会话就当没有 JD
        return []
    if jd == _jd_hot_cache[0]:
        return _jd_hot_cache[1]
    words = extract_jd_hotwords(jd)
    _jd_hot_cache = (jd, words)
    return words


def build_tech_hotwords(
    position: str,
    language: str,
    limit: int = 900,
    custom: Optional[dict] = None,
    extra: Optional[list[str]] = None,
) -> list[str]:
    """从 TECH_VOCAB 提取热词（英文 + 中文，通用/语言/岗位三个词库去重），供 ASR 引擎做偏置。

    custom 是用户按岗位配置的热词（{岗位: 词串}）；"通用" 键与当前岗位键会合并进来，
    每次转写动态读取，改配置无需重建引擎。Whisper 的 hotwords 参数与 FunASR
    paraformer 的 hotword 参数共用。extra 是本场 JD 现抽的词，排在最前面——
    它只在这一场有效，也最容易被后面的长词库挤掉。
    """
    # 自定义热词优先：超长截断从尾部丢，内置词库很长，用户的专属词
    # 若排在后面会被截掉，而它们恰恰是最需要偏置的。
    words: list[str] = list(extra or [])
    if custom:
        for key in ("通用", position):
            words.extend(_split_hotword_text(str(custom.get(key, ""))))
    # 英文词整体排在中文词前面：FunASR 那条链路 limit=400，中英文混排时
    # 「CPU GPU 内存 缓存 数据库 …」这些夹在通用词库里段的中文会把预算吃掉，
    # 尾部的 Python / LoRA / FunctionCall / Dify 直接被截掉（实测 400 字符下
    # 连语言名 Python 都进不了热词表）。分两段收集保证加中文不挤掉原有英文词。
    cjk_words: list[str] = []
    for key in ("通用", language, position):
        vocab = TECH_VOCAB.get(key)
        if not vocab:
            continue
        for w in vocab.split():
            # 否定断言：不能只留「含 ASCII 字母」的词——虾皮/大疆/卓驭/自动驾驶/车载
            # 这类纯中文热词会被整类过滤掉，中文等于零偏置，而它们恰恰是候选端
            # 最常被听错、最需要偏置的专名。含英文或含 CJK 都算有效热词。
            if not w:
                continue
            if any(c.isascii() and c.isalpha() for c in w):
                words.append(w)
            elif _contains_cjk(w):
                cjk_words.append(w)
    words.extend(cjk_words)
    unique = list(dict.fromkeys(words))
    if limit > 0:
        joined = " ".join(unique)
        truncated = joined[:limit]
        if truncated != joined:
            truncated = truncated.rsplit(" ", 1)[0]
        unique = truncated.split()
    return unique


# ---------------------------------------------------------------------------
# Transcription text utilities
# ---------------------------------------------------------------------------

def transcription_significant_len(text: str) -> int:
    if not text:
        return 0
    return len(re.findall(rf"[{_CJK}A-Za-z0-9]", text))


def transcription_for_publish(text: str, min_significant_chars: int = 2) -> Optional[str]:
    t = (text or "").strip()
    if not t:
        return None
    if is_interview_boilerplate_text(t):
        return None
    need = max(1, int(min_significant_chars))
    if transcription_significant_len(t) < need:
        return None
    return t


def join_transcription_fragments(parts: list[str]) -> str:
    qs = [p.strip() for p in parts if p and str(p).strip()]
    if not qs:
        return ""
    acc = qs[0]
    for q in qs[1:]:
        overlap_len = _suffix_prefix_overlap_len(acc, q)
        if overlap_len > 0:
            q = q[overlap_len:].lstrip()
            if not q:
                continue
        need_space = bool(re.search(r"[a-zA-Z0-9]$", acc) and re.match(r"^[a-zA-Z0-9]", q))
        acc = f"{acc} {q}" if need_space else f"{acc}{q}"
    return acc.strip()


def _suffix_prefix_overlap_len(prev: str, cur: str) -> int:
    left = (prev or "").strip()
    right = (cur or "").strip()
    if not left or not right:
        return 0
    max_overlap = min(len(left), len(right), 32)
    for size in range(max_overlap, 0, -1):
        if left[-size:] == right[:size]:
            significant = transcription_significant_len(right[:size])
            if significant >= 4 or size >= 6:
                return size
    return 0


# ---------------------------------------------------------------------------
# ASR question classification
# ---------------------------------------------------------------------------

_FILLER_PREFIX = re.compile(
    r"^(?:"
    r"嗯+|恩+|啊+|呃+|额+|诶+|欸+|唉+|"
    r"那个|这个|就是|然后|所以|"
    r"我想想|让我想想|等一下|等会|等会儿|稍等"
    r")(?:[\s,，。.!！?？;；:：、]+|$)",
    re.IGNORECASE,
)
_BACKCHANNEL = re.compile(
    r"^(?:"
    r"对+|对对+|没错|是的|好|好的|行|可以|嗯+|恩+|啊+|哦+|噢+|"
    r"明白了|知道了|收到|你说得对|你说的对|确实|继续|继续吧|然后呢|还有吗"
    r")(?:[\s,，。.!！?？;；:：、]+|$)",
    re.IGNORECASE,
)
_QUESTION_CUE = re.compile(
    r"((?<!没)什么|怎么|如何|为什么|为何|区别|原理|作用|流程|实现|设计|优化|排查|处理|"
    r"哪些|哪(?:个|部分|块|家|几|方面|种|里|儿)|介绍(?:一下|下)|说(?:一下|下)|讲(?:一下|下)|聊(?:一下|下)|解释(?:一下|下)|"
    r"分析(?:一下|下)?|怎么做|怎么办|有哪些|是否|能不能|可不可以|对比(?:一下|下)?|"
    r"好奇|想了解|了解一下|谈谈|谈一谈|展开讲讲|详细说说|举个例子|继续讲|接着说|"
    # 面试官最常见的口语提问开头：不带任何疑问词，只靠「问一下/你那边」引出题目。
    # 2026-11-09 实测：「嗯，那我问一下你，虾皮的工作。」「我问一下你的实习经历吧。」
    # 都被判成陈述，走出 max_voice / not_viable 后被静默丢弃 —— 这是漏题主力。
    # 叠词形态（「说说 redis 的持久化」「讲讲你们团队分工」「聊聊你最近的项目」）
    # 是面试官最常用的开口方式，上面那组的「说(?:一下|下)」不覆盖它：11-18 复测
    # 这类句子稳定落 candidate，单条 10~15 字撞上 20 字下限被 not_viable DROPPED。
    # 用 (?<!我) 排掉候选人的「我讲讲/我聊聊」，避免自述被当成新题。
    r"问一下|问下|问一问|我问你|想听听|说说看|讲讲看|聊聊看|(?<!我)(?:说说|讲讲|聊聊|谈谈)|"
    # 否定断言：裸「你那边」在陈述里同样高频（「你那边的情况我大概了解了。」），
    # 必须与疑问语气词/疑问短语共现；裸用会把陈述 promote 成题。
    # 但不能只认句尾形态：「你那边团队规模多大」「你那边现在几个人」的疑问词在
    # 句中，收严成 $ 锚点后这两句从 promote 掉成 candidate，单条 <20 字会被
    # is_viable_asr_question_group 丢掉——召回侧允许疑问短语出现在后 12 字内。
    r"(?:你|您|你们)(?:那边|这边)(?=[^，。！？]{0,12}(?:多少|多大|多久|几个|几位|"
    r"哪些|怎么回事|怎么样|如何|什么情况|啥情况))|"
    r"你们公司|你之前|你上次|你平时|你原来)",
    re.IGNORECASE,
)
_DIRECTIVE_QUESTION_CUE = re.compile(
    r"(?:请|你|麻烦|帮我|能否|能不能|可不可以).{0,24}"
    # 否定断言：动词后紧跟「的」是定语从句（「你介绍的那个方案」），不是祈使请求。
    r"(?:介绍|说|讲|聊|解释|分析|设计|实现|排查|优化|比较|总结|展开)(?!的)(?:一下|下)?",
    re.IGNORECASE,
)
_INCOMPLETE_TAIL = re.compile(
    r"(?:因为|所以|然后|但是|并且|或者|以及|如果|比如|例如|就是|那个|这个|首先|其次|再然后)$",
    re.IGNORECASE,
)
# 不确定/否认前缀：命中宽 cue（哪X/裸说）时把 promote 降级，防陈述句成题
_UNCERTAIN_PREFIX = re.compile(
    r"^(?:我不|我没|不太|难说|不好说|说不好|不确定|未必|不一定)",
    re.IGNORECASE,
)
_LOW_VALUE_FRAGMENT = re.compile(
    r"^(?:"
    r"和|因为这个|因为这个呢|然后呢|还有呢|就是这个|什么|什么呢|那个|那个呢|"
    r"那个还是那个东西|继续说|继续说说|说完了是吧|完了是吧|"
    r"还有什么|还是什么|对吧|是吧|"
    r"对(?:[，,。.]?在.*里面)?|嗯+|啊+|哦+|噢+|好+|OK|ok|Uh"
    r")$",
    re.IGNORECASE,
)
_QUESTION_CONSTRAINT_TAIL = re.compile(
    r"(?:不要|别|先不|不用|不需要|无需).{0,12}(?:结合|联系|套|带入|展开).{0,12}(?:项目|简历|经历)|"
    r"(?:不要|别|先不|不用|不需要|无需).{0,12}(?:项目|简历|经历)|"
    r"(?:只讲|就讲|单独讲).{0,12}(?:概念|原理|区别|核心|技术)",
    re.IGNORECASE,
)
_QUESTION_SPLIT = re.compile(r"[？?]+")
_QUESTION_CONNECTOR_SPLIT = re.compile(
    r"(?:[，,；;]\s*|\s+)(?=(?:再说|再讲|再聊|然后|另外|还有|还有一个|顺便|"
    r"第二个问题|另一个问题|下一个问题))",
    re.IGNORECASE,
)
_SENTENCE_START_AFTER_SPLIT = re.compile(
    r"^(?:那|那么|然后|所以|但是|不过|另外|还有|以及|就是|呃|额|哎|噢|"
    r"请问|能不能|可不可以|为什么|怎么|如何|什么)",
)
_ASR_GARBAGE_PUNCT = re.compile(r"(?<=[\u4e00-\u9fffA-Za-z0-9])[？?](?=[\u4e00-\u9fffA-Za-z0-9])")
_ASR_TRAILING_TECH_TAG = re.compile(
    r"(?:[。.!！?？,，;；:：、\s]|^)(JVM|SQL|Redis|Java|Python|MySQL|Kafka|HTTP)$",
    re.IGNORECASE,
)
_INTERVIEW_BOILERPLATE = re.compile(
    r"(?:"
    r"欢迎参与(?:ai)?面试|欢迎参加.*面试|我是本次的面试官|这是一个相互了解的机会|"
    r"为保障公平|全程面试记录将被存档|取消资格|永久拉黑|"
    r"如果音量过大或过小请调整|请调整你的设备音量|"
    r"时间差不多了|今天的面试就先|我们今天的面试就先|"
    r"突发情况|超时将自动结束|返回超时将自动结束|"
    r"谢谢参加本次面试|好再见|请问你.*还有什么其他的问题"
    r")",
    re.IGNORECASE,
)

AsrQuestionCandidate = Literal["ignore", "candidate", "promote"]


def _strip_filler_prefix(text: str) -> str:
    t = (text or "").strip()
    prev = None
    while t and t != prev:
        prev = t
        t = _FILLER_PREFIX.sub("", t).strip()
    return t


def normalize_transcription_for_analysis(text: str) -> str:
    t = _strip_filler_prefix((text or "").strip())
    t = _ASR_GARBAGE_PUNCT.sub("", t)
    t = re.sub(r"\s+", " ", t)
    t = t.strip(" \t\r\n,，。.!！?？;；:：、")
    t = _ASR_TRAILING_TECH_TAG.sub("", t).strip(" \t\r\n,，。.!！?？;；:：、")
    return t


def is_interview_boilerplate_text(text: str) -> bool:
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return True
    if transcription_significant_len(normalized) < 6:
        return False
    return bool(_INTERVIEW_BOILERPLATE.search(normalized))


def split_question_like_text(text: str) -> list[str]:
    raw = (text or "").strip()
    if not raw:
        return []
    raw_parts = [p for p in _QUESTION_SPLIT.split(raw) if p and p.strip()]
    if not raw_parts:
        raw_parts = [raw]
    merged: list[str] = []
    for part in raw_parts:
        stripped = part.strip()
        if not stripped:
            continue
        if merged and not _SENTENCE_START_AFTER_SPLIT.match(stripped):
            merged[-1] = merged[-1] + "？" + stripped
        else:
            merged.append(stripped)
    out: list[str] = []
    for part in merged:
        subparts = _QUESTION_CONNECTOR_SPLIT.split(part)
        for sub in subparts:
            cleaned = normalize_transcription_for_analysis(sub)
            if cleaned:
                out.append(cleaned)
    deduped: list[str] = []
    for item in out:
        if not deduped or deduped[-1] != item:
            deduped.append(item)
    return deduped


def is_backchannel_text(text: str) -> bool:
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return True
    normalized = re.sub(r"^(?:嗯+|恩+|啊+|呃+|额+|诶+|欸+|哦+|噢+)", "", normalized).strip()
    if not normalized:
        return True
    return bool(_BACKCHANNEL.fullmatch(normalized))


def classify_asr_question_candidate(
    text: str,
    min_significant_chars: int = 4,
) -> tuple[AsrQuestionCandidate, str]:
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return "ignore", ""
    if is_interview_boilerplate_text(normalized):
        return "ignore", normalized
    backchannel_cleaned = re.sub(r"^(?:嗯+|恩+|啊+|呃+|额+|诶+|欸+|哦+|噢+)", "", normalized).strip()
    if is_backchannel_text(normalized):
        return "ignore", backchannel_cleaned or normalized
    sig = transcription_significant_len(normalized)
    need = max(2, int(min_significant_chars))
    has_question_mark = "?" in text or "？" in text
    has_question_cue = bool(_QUESTION_CUE.search(normalized))
    has_directive_cue = bool(_DIRECTIVE_QUESTION_CUE.search(normalized))
    # 与 question_closure 共用同一套语气词判定：裸 吧/么 不算问号，
    # 否则「没什么」「就这样吧」在这里也会被 promote 成题。
    has_tail_question = _has_tail_question_signal(normalized)
    incomplete_tail = bool(_INCOMPLETE_TAIL.search(normalized))
    low_value_fragment = bool(_LOW_VALUE_FRAGMENT.fullmatch(normalized))
    constraint_tail = bool(_QUESTION_CONSTRAINT_TAIL.search(normalized))
    if constraint_tail and sig >= max(3, need):
        return "candidate", normalized
    if low_value_fragment:
        return "ignore", normalized
    if has_question_mark and sig >= 2:
        return "promote", normalized
    if has_question_cue or has_directive_cue:
        # 本轮新增的宽「哪X」cue 有误触发面（「我不确定哪部分是对的」是陈述句）：
        # 不确定前缀 + 仅哪X命中时降级为 candidate，靠长度/问号信号兜底
        if _UNCERTAIN_PREFIX.match(normalized) and re.search(
            r"哪(?:个|部分|块|家|几|方面|种|里|儿)", normalized
        ):
            if sig >= need:
                return "candidate", normalized
            return "ignore", normalized
        return "promote", normalized
    if has_tail_question and sig >= max(3, need - 1):
        return "promote", normalized
    if incomplete_tail:
        if sig >= need:
            return "candidate", normalized
        return "ignore", normalized
    if not has_question_mark and not has_question_cue and not has_directive_cue and not has_tail_question:
        if sig < 8:
            return "ignore", normalized
    if sig >= need:
        return "candidate", normalized
    return "ignore", normalized


def is_asr_question_constraint_tail(text: str) -> bool:
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return False
    return bool(_QUESTION_CONSTRAINT_TAIL.search(normalized))


def is_viable_asr_question_group(
    texts: list[str],
    min_significant_chars: int = 4,
    *,
    force_promote: bool = False,
) -> bool:
    cleaned_parts: list[str] = []
    # force_promote：调用方从源头传入"原始 publish 带问号"——texts 里的文本
    # 已被 normalize 剥掉 ？，在这里查是查不到的
    saw_promote = bool(force_promote)
    for text in texts:
        # 原文里的问号是最强的问题信号：_QUESTION_SPLIT 切句会把 ？ 丢掉，
        # 切出的短句（如「项目里你负责哪部分」）在 classify 里拿不到问号、
        # 又没有 cue 词时会被误判 candidate 进而在下方按长度误杀（2026-11-08
        # 回放实测：8-10 字真问题被 not_viable 吞）。原文带 ？ 直接视为 promote。
        if ("？" in text) or ("?" in text):
            saw_promote = True
        parts = split_question_like_text(text) or [normalize_transcription_for_analysis(text)]
        for part in parts:
            if not part:
                continue
            kind, cleaned = classify_asr_question_candidate(part, min_significant_chars)
            if cleaned:
                cleaned_parts.append(cleaned)
            if kind == "promote":
                saw_promote = True
    if saw_promote:
        # 否定断言：force_promote 不是免检通行证。它只说明「源头原文带问号」，
        # 而「嗯？」「啊？」同样带问号——原来无条件 return True，等于用一句噪声
        # 绕过了下面全部信息量下限。这里只放宽到 candidate 的长度门槛
        # （单条最短长度），最小信号长度下限照旧保留。
        total_sig = transcription_significant_len("".join(cleaned_parts))
        if total_sig == 0:
            total_sig = sum(transcription_significant_len(t) for t in texts)
        return total_sig >= max(3, int(min_significant_chars))
    if len(cleaned_parts) >= 2:
        return True
    if len(cleaned_parts) == 1:
        # 长语音不可能只是语气词：单条足够长的 candidate 也允许成题，否则口语化提问
        # （无 cue 词、无问号，如「……我很好奇……做了哪些数据清洗……」）会被静默吞掉。
        # 2026-11-03 面试实测：57 字真实问题因该门禁被丢弃。
        # 阈值取 20：面试官 20 字以上的无信号陈述通常也是实质内容；
        # 更短的陈述/过渡句（如「从产品角度一般是运营、产品、研发、测试」）继续丢弃。
        return transcription_significant_len(cleaned_parts[0]) >= 20
    merged = "".join(cleaned_parts)
    return transcription_significant_len(merged) >= max(3, int(min_significant_chars))


def build_asr_question_group_text(texts: list[str], max_items: int = 4, *, force_promote: bool = False) -> str:
    items: list[str] = []
    for text in texts:
        parts = split_question_like_text(text) or [normalize_transcription_for_analysis(text)]
        for part in parts:
            if not part:
                continue
            kind, cleaned = classify_asr_question_candidate(part, 2)
            # force_promote：源头已确认原始 pub 带问号（classify 看到的切句
            # 已被剥掉 ？），无 cue 短问句在这里不得再被 ignore 一次，
            # 否则 viability 放行了、build 又以 empty_text 丢掉
            if kind == "ignore" and not force_promote:
                continue
            part = cleaned or part
            if not items or items[-1] != part:
                items.append(part)
    items = [it for it in items if len(it) >= 3 or it == items[0]]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) > max_items:
        # 超限裁剪必须留痕：静默丢掉的中间句往往是真正的第二问（红队面 3）
        _log.warning(
            "ASR_GROUP_TRUNCATED total=%d kept=%d dropped=%r",
            len(items),
            max_items,
            items[1:-(max_items - 1)] if max_items > 1 else items[1:],
        )
        items = [items[0], *items[-(max_items - 1):]]
    followups = "\n".join(f"{idx}. {item}" for idx, item in enumerate(items[1:], start=1))
    return (
        "以下内容来自同一轮实时面试中的连续追问，请合并理解，优先回答最后一个追问，并兼顾前文上下文。\n\n"
        f"主问题：{items[0]}\n\n"
        f"连续追问：\n{followups}"
    )


# ---------------------------------------------------------------------------
# Follow-up detection (cross-turn)
# ---------------------------------------------------------------------------
# 2026-11-04 语料校准（87 条 followup=True 中 ~33 条误判，昨晚 8/8 全错）：
# 裸"那/那么/那个/这个/继续/接着/具体/详细"是中文高频非回指词，面试官切题句式
# （"好的明白了那接下来…""我们继续讨论下一个问题"）必然命中。判定顺序：
# 硬回指 -> 英文 cue -> 新题推进词一票否决 -> 请求展开 -> 语境化弱 cue -> 短代词/重叠。
# （审查 P1-4：展开类词必须排在 veto 之后——"最后一个问题，详细讲讲你的毕业设计"
#   是新题，不能被"详细讲讲"抢先判成追问；"上一个"收紧为"上一个问题/题/轮"，
#   避免"介绍一下上一个项目"误判。）

# 硬回指：明确指向上一轮话语的词（唯一允许压过 veto 的信号）
_FOLLOWUP_HARD_RE = re.compile(
    r"(?:"
    r"刚才|刚刚|你刚说|你刚提到|上面说的|前面说的|"
    r"上一个(?:问题|题|轮|回答|版本)|上一轮"
    r")",
    re.IGNORECASE,
)

# 请求展开：请面试官深入刚讲的内容（在 veto 之后判定；新题也可能带这些动词）
_FOLLOWUP_STRONG_RE = re.compile(
    r"(?:"
    r"展开讲|详细讲讲|详细讲|更详细|再说一下|再讲一下|"
    r"继续说|继续讲|继续聊|接着说|接着讲|补充一下|举(?:一?个)?(?:别的?|其他|另一?个?)?例子|比如说|"
    r"为什么不|真的吗|确定吗|啥意思|什么意思"
    r")",
    re.IGNORECASE,
)

# 新题推进词：面试官切题的固定句式，命中即一票否决追问
# （语料核对：全部误判案例含至少一个推进词；真追问 0 例含这些词）
_NEW_QUESTION_VETO_RE = re.compile(
    r"(?:"
    r"接下来|下一个问题|下一题|下一个|换个话题|进入下一题|先聊到这里|聊到这里|"
    r"往下进行|开始面试|最后一个问题|我们继续讨论|"
    r"请描述|请解释|请讲讲|请说说|请你分享|请分享|能否分享|能否聊聊|能否请你|"
    r"能否说说|分享一次|讲述一下|介绍一下|介绍下|简单介绍|自我介绍|我想了解|请结合|首先请"
    r")",
    re.IGNORECASE,
)

# 语境化弱 cue：裸词加约束，只在明确承接/追击语境才算追问
_FOLLOWUP_CUES = re.compile(
    r"(?:"
    r"那如果|那万一|那要是|那是不是|那会怎样|那会出现|那怎么办|"
    r"那怎么(?:解决|处理|验证|排查|优化|改进)|"
    r"这个怎么|那个怎么|这个问题怎么|"
    r"那能(?:讲|说|聊)|那你能(?:讲|说|聊)|"
    r"具体(?:讲|说说|说下|展开)|深入(?:讲|说说|聊)"
    r")",
    re.IGNORECASE,
)
_ENGLISH_FOLLOWUP_CUES = re.compile(
    r"(?:"
    r"\byou\s+(?:just\s+)?(?:said|mentioned)\b|"
    r"\b(?:previous|last)\s+(?:one|round|question|answer)\b|"
    r"\bfollow(?:ing)?\s*up\b|"
    r"\b(?:can|could)\s+you\s+elaborate\b|"
    r"\btell\s+me\s+more\b|"
    r"\bgive\s+(?:me\s+)?an\s+example\b|"
    r"\bwhy\s+not\b|"
    r"\bhow\s+(?:did|would|do)\s+you\s+(?:validate|verify|test|handle|solve|improve)\s+(?:it|that|this)\b"
    r")",
    re.IGNORECASE,
)

_PRONOUN_FOLLOWUP = re.compile(
    r"^(?:那|那么|然后|所以|但是|不过|另外|还有|以及).*(?:呢|吗|么|吧|\?|？)$"
)

# group 包装词会混进 prev_question，关键词重叠判定时要剔除
_WRAP_KEYWORDS = {"主问题", "连续追问", "追问", "上下文", "合并理解", "优先回答"}


def classify_followup(
    text: str,
    prev_question: str,
    prev_answer: str,
) -> bool:
    """Heuristically decide whether *text* is a follow-up to the previous Q&A.

    判定顺序：硬回指 -> 英文 cue -> 新题推进词否决 -> 请求展开 -> 语境化弱 cue ->
    短"那"开头 -> 短代词/关键词重叠。
    """
    if not text or not prev_question:
        return False
    normalized = normalize_transcription_for_analysis(text)
    if not normalized:
        return False

    if _FOLLOWUP_HARD_RE.search(normalized):
        return True

    if _ENGLISH_FOLLOWUP_CUES.search(normalized):
        return True

    # 新题推进词一票否决：面试官已切到下一题，无论还有多少弱 cue 都不算追问
    if _NEW_QUESTION_VETO_RE.search(normalized):
        return False

    # 请求展开类词在 veto 之后判定：新题（"最后一个问题，详细讲讲…"）优先按新题处理
    if _FOLLOWUP_STRONG_RE.search(normalized):
        return True

    if _FOLLOWUP_CUES.search(normalized):
        return True

    # 短"那/那么"开头话语（<16 字）几乎总是承接上一轮；新题即使以"那"开头
    # 也是长句且含推进词（已被上面 veto 拦下）
    if len(normalized) < 16 and re.match(r"^(?:那|那么)", normalized):
        return True

    if len(normalized) < 15 and _PRONOUN_FOLLOWUP.match(normalized):
        return True

    if len(normalized) < 12 and not any(c in normalized for c in "？?"):
        prev_norm = normalize_transcription_for_analysis(prev_question)
        if prev_norm:
            prev_keywords = set(re.findall(r"[\u4e00-\u9fff]{2,}", prev_norm))
            prev_keywords -= _WRAP_KEYWORDS
            cur_keywords = set(re.findall(r"[\u4e00-\u9fff]{2,}", normalized))
            if prev_keywords and cur_keywords and cur_keywords & prev_keywords:
                return True

    return False
