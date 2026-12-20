"""엔티티 해소: 글 속의 이름을 그래프의 id로 바꾼다.

같은 사람이 "이재휘", "이재휘 선임", "jaehwi", OCR이 잘못 읽은 "이재휘 @6"으로 나오고,
같은 문서가 "OPS-03 2판", "OOM 대응 문서 최신판"으로 나온다. 여기서 정한 id가 같아야 그래프에서 한 점이 된다.

순서: 정확한 별칭 → 직함 떼고 다시 → 비슷한 글자(OCR 오류) → 못 찾으면 None (새 엔티티로 만들지는 부르는 쪽이 정한다)
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

TITLES = ("본부장", "팀장", "책임", "선임", "사원", "인턴", "대표이사")
_PUNCT = re.compile(r"[\s\-_·•.,()\[\]{}'\"“”‘’/|:;~!?@#&*+=<>]")


def norm(s: str) -> str:
    """비교용 정규화: NFKC(전각 → 반각), 소문자, 공백·기호 제거."""
    s = unicodedata.normalize("NFKC", s or "").lower()
    return _PUNCT.sub("", s)


def strip_title(name: str) -> tuple[str, str | None]:
    s = re.sub(r"\(.*?\)", "", name).strip()
    for t in TITLES:
        if s.endswith(t):
            return s[: -len(t)].strip(), t
    return s, None


@dataclass
class Resolver:
    """별칭 사전. 그룹웨어 사용자·팀, 문서 제목, 서버·서비스 이름으로 채운다(etl/pipeline.py의 build_resolver)."""
    aliases: dict[str, set[str]] = field(default_factory=dict)        # norm(alias) → {id}
    titles: dict[str, set[str]] = field(default_factory=dict)         # 직함 → {person id} (본부장 → dongho)
    fuzzy_min: float = 0.7

    def add(self, ent_id: str, *names: str) -> None:
        for n in names:
            k = norm(n)
            if k:
                self.aliases.setdefault(k, set()).add(ent_id)

    def add_person(self, ent_id: str, name: str, title: str | None = None, user_id: str | None = None) -> None:
        self.add(ent_id, name, *( [f"{name} {title}", f"{name}{title}"] if title else []), *([user_id] if user_id else []))
        if title:
            self.titles.setdefault(title, set()).add(ent_id)

    # ------------------------------------------------------------
    def lookup(self, text: str, prefix: str | None = None, *, fuzzy: bool = True) -> str | None:
        """한 이름 → id 하나. 후보가 여럿이면(동명이인 등) None."""
        def pick(ids):
            ids = {i for i in ids if prefix is None or i.startswith(prefix + ":")}
            return next(iter(ids)) if len(ids) == 1 else None

        k = norm(text)
        if not k:
            return None
        if k in self.aliases and (hit := pick(self.aliases[k])):
            return hit
        base, title = strip_title(text)
        if norm(base) in self.aliases and (hit := pick(self.aliases[norm(base)])):
            return hit
        if not base and title and title in self.titles and (hit := pick(self.titles[title])):
            return hit                                     # "본부장"처럼 직함만 쓴 경우: 그 직함이 한 명뿐이면
        if title and not base:
            return None
        if fuzzy and len(k) >= 3:
            best, score = None, 0.0
            for a, ids in self.aliases.items():
                if prefix and not any(i.startswith(prefix + ":") for i in ids):
                    continue
                if abs(len(a) - len(k)) > 3:
                    continue
                sm = SequenceMatcher(None, k, a)
                if sm.find_longest_match(0, len(k), 0, len(a)).size < 3:    # 세 글자 이상 이어서 같아야
                    continue
                r = sm.ratio()
                if r > score:
                    best, score = a, r
            if best and score >= self.fuzzy_min:
                return pick(self.aliases[best])
        return None

    def people(self, text: str) -> list[str]:
        """"박지영 팀장, 이재휘 선임" / "박지영, 이서준, 최하은 (이재휘 선임은 세미나 출장)" → [id, ...]
        괄호 안은 빠진 사람에 대한 설명이라 넣지 않는다."""
        text = re.sub(r"\(.*?\)", "", text)
        out = []
        for part in re.split(r"[,、/·]| 외 ", text):
            part = part.strip()
            if not part or re.search(r"\d+명", part):
                continue
            pid = self.lookup(part, "person")
            if pid and pid not in out:
                out.append(pid)
        return out


# ---------------------------------------------------------------- 문서·조항 참조
DOC_ID = re.compile(r"\b(POL|OPS|INC|MTG|PUR|SCN|GUIDE|RPT)-([0-9A-Z]+)(?:\s*(\d)판)?")
POLICY_TITLES = {"정보보안 규정": "POL-SEC", "구매 규정": "POL-BUY", "문서 관리 및 보존 규정": "POL-REC",
                 "출장 및 여비 규정": "POL-TRV"}
# 규정 이름은 글자 사이 띄어쓰기가 달라도 받는다 (OCR: "정 보 보안 규정")
_TITLE_RE = "|".join(r"\s*".join(map(re.escape, t.replace(" ", ""))) for t in POLICY_TITLES)
CLAUSE = re.compile(rf"({_TITLE_RE})?\s*제\s*(\d+)\s*조(?:\s*(\d+)\s*항)?")
_BY_NORM = {t.replace(" ", ""): v for t, v in POLICY_TITLES.items()}


def doc_refs(text: str, known: set[str]) -> list[str]:
    """글 속 문서 번호 → doc id. "OPS-03 2판"처럼 판을 붙이면 그 판의 id(OPS-03v2)로."""
    out = []
    for m in DOC_ID.finditer(text):
        base = f"{m.group(1)}-{m.group(2)}"
        cands = [base + f"v{m.group(3)}"] if m.group(3) else []
        cands += [base] + [k for k in known if k.startswith(base) and len(k) <= len(base) + 1]
        hit = next((c for c in cands if c in known), None)
        if hit and hit not in out:
            out.append(hit)
    return out


def clause_refs(text: str, default_policy: str | None = None) -> list[tuple[str, int, str]]:
    """"정보보안 규정 제12조", "구매 규정 제3조 3항", 같은 문서 안의 "제13조에 따라" → [(정책 id, 조, 앞뒤 글)]
    규정 이름이 없으면 default_policy(같은 규정 안에서 다른 조를 부를 때)를 쓴다. 그것도 없으면 건너뛴다."""
    out = []
    last_policy = default_policy
    for m in CLAUSE.finditer(text):
        pol = _BY_NORM.get(re.sub(r"\s", "", m.group(1))) if m.group(1) else last_policy
        if m.group(1):
            last_policy = pol
        if not pol:
            continue
        ctx = text[max(0, m.start() - 40): m.end() + 40]
        key = (pol, int(m.group(2)))
        if key not in [(p, n) for p, n, _ in out]:
            out.append((pol, int(m.group(2)), ctx))
    return out


BASED_ON = re.compile(r"(에 따라|에 따른|을 따르|를 따르|에 근거|규정상)")


def is_based_on(ctx: str) -> bool:
    """조항을 근거로 삼는 말투인지(→ basedOn), 그냥 언급인지(→ references)."""
    return bool(BASED_ON.search(ctx))


# ---------------------------------------------------------------- 서버
SERVER = re.compile(r"([1-3])\s*호기|([1-3])\s*·\s*([1-3])\s*호기")


def servers(text: str) -> list[str]:
    out = []
    for m in re.finditer(r"((?:[1-3]\s*[·,]\s*)*[1-3])\s*호기", text):
        for n in re.findall(r"[1-3]", m.group(1)):
            sid = f"server:{n}호기"
            if sid not in out:
                out.append(sid)
    return out
