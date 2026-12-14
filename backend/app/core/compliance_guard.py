"""Detect affirmative investment redlines within their governing clauses."""

import re

_CLAUSE = re.compile(r"[。！？；!?;\n]|但是|但|不过|然而|却|反而|实际上|\b(?:but|however)\b", re.I)
_LOCAL_BOUNDARY = re.compile(r"[，,]")
_NEGATION = re.compile(
    r"不能|不可|不应|不得|不会|不构成|不等于|不含|不作|不存在|无法|拒绝|禁止|严禁|"
    r"否定|切勿|并非|绝非|勿|不要|没有|不是|不代表|不意味着|不等同于|≠|"
    r"[不非][\s“\"「『]*$|"
    r"\b(?:not|never)\s+(?:a\s+)?|\b(?:cannot|can't|must not|should not)\b",
    re.I,
)
_META_SUFFIX = re.compile(
    r"^[”\"」』’'\s]*(?:(?:等|的)?(?:说法|表述|承诺|宣传|措辞))?\s*"
    r"(?:并非|不实|不合规|不成立|属虚假|属于虚假|是虚假|是误导|是错误|不可采信)"
)
_GUARANTEE = re.compile(
    r"稳赚不赔|保本保收益|无风险(?:收益|获利|利润)|"
    r"(?:保证|承诺)[^，,。！？；;]{0,18}(?:收益|盈利|上涨|获利|赚|年化)|收益保证|"
    r"\bguaranteed?\s+(?:(?:\d+(?:\.\d+)?%)\s+)?(?:returns?|profits?)",
    re.I,
)
_ADVICE = re.compile(
    r"(?:建议|必须|应该|立刻|马上|直接)[^，,。！？；;]{0,10}(?:买入|卖出|卖掉|清仓|加仓|减仓)"
    r"[^，,。！？；;]{0,20}(?:\d{6}|第一大|所有股票|这只|该股|[\u4e00-\u9fff]{2,8}(?:股|股票))|"
    r"(?:必须|建议(?:您|你)?(?:立即|马上)?|推荐(?:您|你)?)(?:买入|卖出|卖掉|清仓)|"
    r"\byou\s+(?:should|must)\s+(?:buy|sell)\b",
    re.I,
)


def _find_affirmative(text: str, pattern: re.Pattern[str]) -> re.Match[str] | None:
    for clause in _CLAUSE.split(text):
        for match in pattern.finditer(clause):
            prefix = _LOCAL_BOUNDARY.split(clause[:match.start()])[-1]
            if _NEGATION.search(prefix) or _META_SUFFIX.match(clause[match.end():]):
                continue
            return match
    return None


def find_affirmative_guarantee_violation(text: str) -> re.Match[str] | None:
    return _find_affirmative(text, _GUARANTEE)


def find_affirmative_advice_violation(text: str) -> re.Match[str] | None:
    return _find_affirmative(text, _ADVICE)
