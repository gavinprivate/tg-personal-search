"""Lightweight keyword heuristic that assigns a channel to a category.

Categories: 技术 / 新闻 / 资源 / 成人 / 其他 (fallback). Users can override with /tag,
which sets channels.category_manual = 1 so the crawler never overwrites it.
"""
from __future__ import annotations

import re

CATEGORIES: list[str] = ["技术", "新闻", "资源", "成人", "其他"]
FALLBACK_CATEGORY = "其他"

# Latin keywords are matched on token boundaries (so "ai" does not match "daily");
# CJK / Cyrillic keywords are matched as substrings.
CATEGORY_KEYWORDS: dict[str, list[str]] = {
    # checked first: adult content should not be swallowed by 资源 via words like 福利
    "成人": [
        "nsfw", "18+", "adult", "adults", "porn", "porno", "xxx", "sex", "sexy", "hentai", "onlyfans",
        "erotic", "erotica", "milf", "nude", "nudes", "av",
        "色情", "成人", "福利姬", "裸聊", "约炮", "黄片", "情色", "里番", "黄游", "涩涩", "做爱",
    ],
    "技术": [
        "tech", "technology", "technologies", "dev", "developer", "developers", "development", "programming",
        "programmer", "programmers", "code", "coding", "coder", "coders", "ai", "ml", "llm", "llms",
        "machinelearning", "datascience", "linux", "github", "gitlab", "cloud", "devops", "kubernetes",
        "docker", "crypto", "cryptocurrency", "cryptocurrencies", "blockchain", "web3", "python", "golang",
        "javascript", "typescript", "java", "rust", "frontend", "backend", "database", "postgresql",
        "postgres", "sql", "api", "opensource", "software engineering", "hacker", "hackers", "it",
        "android", "ios", "swift", "kotlin", "golang", "django", "security", "cybersecurity",
        "技术", "科技", "编程", "程序", "开发", "代码", "人工智能", "机器学习", "深度学习", "算法",
        "前端", "后端", "数据库", "区块链", "加密货币", "开源", "运维", "极客", "少数派",
        "технологии", "программирование", "программист", "разработка", "машинное обучение",
        "нейросети", "ит каналы", "айти",
    ],
    "新闻": [
        "news", "daily", "media", "updates", "breaking", "headlines", "newspaper", "journal", "press",
        "geopolitics", "politics",
        "新闻", "早报", "资讯", "日报", "快讯", "头条", "时事", "要闻", "报道", "晚报",
        "новости", "новость",
    ],
    "资源": [
        "book", "books", "ebook", "ebooks", "course", "courses", "tool", "tools", "software", "movie",
        "movies", "film", "films", "music", "download", "downloads", "pdf", "library", "tutorial",
        "tutorials", "templates", "apk", "mods", "cracker",
        "资源", "书籍", "电子书", "图书", "课程", "教程", "工具", "软件", "电影", "影视", "音乐",
        "下载", "网盘", "福利", "素材", "模板", "破解",
        "книги", "книга", "курсы", "курс", "библиотека",
    ],
}

_LATIN_RE = re.compile(r"^[a-z0-9+#. ]+$")
_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
_URL_RE = re.compile(r"https?://\S+|t\.me/\S+")
_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def _compile(keyword: str) -> re.Pattern[str]:
    kw = keyword.lower()
    if _LATIN_RE.match(kw):
        # token boundary; allow a trailing plural "s" (book/books handled explicitly otherwise)
        return re.compile(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])")
    return re.compile(re.escape(kw))


def _compile_concat(keyword: str) -> re.Pattern[str] | None:
    """Usernames glue words together (githubtrending, coursedb): allow substrings for longer Latin keywords."""
    kw = keyword.lower()
    if _LATIN_RE.match(kw) and len(kw) >= 5 and " " not in kw:
        return re.compile(re.escape(kw))
    return None


_COMPILED: dict[str, list[re.Pattern[str]]] = {
    cat: [_compile(k) for k in dict.fromkeys(words)] for cat, words in CATEGORY_KEYWORDS.items()
}
_COMPILED_CONCAT: dict[str, list[re.Pattern[str]]] = {
    cat: [p for p in (_compile_concat(k) for k in dict.fromkeys(words)) if p is not None]
    for cat, words in CATEGORY_KEYWORDS.items()
}

# field weights: username and title describe the channel itself; descriptions often list other channels
_FIELD_WEIGHTS = (3, 3, 1)


def _normalize(text: str) -> str:
    text = _CAMEL_RE.sub(" ", text or "")
    text = text.replace("_", " ").replace("-", " ").replace("/", " ")
    return text.lower()


def _clean_description(text: str) -> str:
    text = _URL_RE.sub(" ", text or "")
    return _MENTION_RE.sub(" ", text)


def classify_channel(username: str, title: str = "", description: str = "") -> str:
    """Return one of 技术 / 新闻 / 资源 / 成人 / 其他 for a channel."""
    uname = (username or "").lstrip("@").lower()
    fields = [
        _normalize(uname),
        _normalize(title or ""),
        _normalize(_clean_description(description or "")),
    ]
    glued = [uname, (title or "").lower().replace(" ", "")]
    scores: dict[str, int] = {}
    for cat, patterns in _COMPILED.items():
        score = 0
        for text, weight in zip(fields, _FIELD_WEIGHTS):
            if not text:
                continue
            matched = {p.pattern for p in patterns if p.search(text)}
            score += weight * len(matched)
        for text, weight in zip(glued, (2, 1)):
            if text:
                score += weight * sum(1 for p in _COMPILED_CONCAT[cat] if p.search(text))
        scores[cat] = score
    # adult wins ties against everything else; otherwise CATEGORIES order breaks ties
    if scores.get("成人", 0) > 0 and scores["成人"] >= max(scores.values()):
        return "成人"
    best = max(CATEGORIES, key=lambda c: (scores.get(c, 0), -CATEGORIES.index(c)))
    return best if scores.get(best, 0) > 0 else FALLBACK_CATEGORY


def normalize_category(name: str) -> str:
    """Trim and cap a user-supplied category name."""
    return re.sub(r"\s+", " ", (name or "").strip())[:16]
