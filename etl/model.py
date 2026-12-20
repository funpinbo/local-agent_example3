"""ETL 단계 사이를 오가는 자료 모양. 모두 dict로 바꿀 수 있어서(MSDF 산출물, JSON 로그) 그대로 저장된다."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class SourceFile:
    path: str              # 문서 폴더 기준 상대 경로 (policy/security_policy.pdf) → 문서를 가리키는 키
    sha256: str
    size: int
    mtime: float
    format: str            # md | docx | xlsx | pdf | scan  (확장자가 아니라 파일 내용으로 판단)
    pages: int = 0


@dataclass
class Block:
    """파서가 만든 글 덩어리 하나. 청킹·메타데이터·그래프 추출이 모두 이것을 본다."""
    kind: str                              # heading | para | list | table
    text: str = ""
    level: int = 0                         # heading: 0=문서 제목, 1=장/절, 2=조
    rows: list[list[str]] = field(default_factory=list)   # table
    page: int = 0                          # 1부터 (pdf·scan), 나머지는 0
    path: list[str] = field(default_factory=list)          # 이 블록 위의 제목들 (제목 > 장 > 조)

    def as_text(self) -> str:
        if self.kind == "table":
            return "\n".join(" | ".join(r) for r in self.rows)
        return self.text


@dataclass
class Parsed:
    file: SourceFile
    blocks: list[Block]
    props: dict = field(default_factory=dict)       # 파일 속성 (docx 작성자, pdf 메타데이터)
    removed: list[str] = field(default_factory=list)  # 지운 머리글·바닥글
    ocr: dict | None = None                          # {"engine": ..., "confidence": ...}
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "\n".join(b.as_text() for b in self.blocks)

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Parsed":
        return Parsed(file=SourceFile(**d["file"]), blocks=[Block(**b) for b in d["blocks"]],
                      props=d.get("props", {}), removed=d.get("removed", []), ocr=d.get("ocr"),
                      warnings=d.get("warnings", []))


@dataclass
class DocMeta:
    doc_id: str
    title: str
    type: str | None = None
    team: str | None = None
    owner: str | None = None
    date: str | None = None
    version: str | None = None
    status: str = "유효"
    provenance: dict = field(default_factory=dict)     # 필드 → content | props | path | register


@dataclass
class Chunk:
    chunk_id: str          # <doc_id>:<strategy>:<seq>
    doc_id: str
    strategy: str
    seq: int
    text: str              # 임베딩·색인에 쓰는 글 (제목 경로를 앞에 붙인 것)
    body: str              # 원문 부분만
    heading_path: list[str]
    pages: list[int]
    kind: str              # text | table
    sha: str

    def to_dict(self) -> dict:
        return asdict(self)
