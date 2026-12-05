from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class Job:
    key: str               # unique id: "<source>:<board>:<job id>"
    company: str
    title: str
    location: str
    url: str
    source: str            # greenhouse | lever | ashby | smartrecruiters | workday | oracle
    posted: str = ""
    description: str = ""
    # filled in later
    tier: str = ""         # "preferred" | "other"
    match: str = ""        # "title" | "description" | "maybe" (generic title, description not checked yet)
    exp: str = ""          # experience the posting asks for, e.g. "2-4" or "5+" (parsed from the text)
    detail_ref: dict = field(default_factory=dict)  # info needed to fetch the full description later

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
