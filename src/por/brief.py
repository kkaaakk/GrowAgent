"""Planning output and versioned human decisions shared by the Run and HTTP API."""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    model_validator,
)

from por.data_platform.evidence import CaseId, ResearchCase
from por.images import MAX_IMAGES, MAX_IMAGES_BYTES, ImageInput, encoded_size

MAX_CLARIFICATIONS = 3
MAX_EDITS = 3
MAX_AI_EDITS = 3
BriefText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)
]
AnswerText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: CaseId = "xibei-2025-09"
    focus: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
        ]
        | None
    ) = None
    images: list[ImageInput] = Field(default_factory=list, max_length=MAX_IMAGES)

    @model_validator(mode="after")
    def validate_upload_size(self) -> "ResearchRequest":
        if (
            sum(len(item.data) for item in self.images)
            > encoded_size(MAX_IMAGES_BYTES) + 4 * MAX_IMAGES
        ):
            raise ValueError("Images exceed the total byte limit.")
        return self

    def question(self, case: ResearchCase) -> str:
        text = (
            f"事件：{case.title}\n时间窗：{case.start} 至 {case.end}\n{case.question}"
        )
        if self.focus:
            text += f"\n在此案例范围内优先关注：{self.focus}"
        return text


class PlanQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,40}$")
    text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ]


class PlanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["ready", "ask_user"]
    questions: list[PlanQuestion] = Field(max_length=4)
    brief_md: str = Field(max_length=12000)

    @model_validator(mode="after")
    def validate_decision(self) -> "PlanDecision":
        self.brief_md = self.brief_md.strip()
        if self.action == "ready":
            if self.questions or not self.brief_md:
                raise ValueError(
                    "A ready plan requires a nonempty Brief and no questions."
                )
        elif (
            self.brief_md
            or not self.questions
            or len({q.id for q in self.questions}) != len(self.questions)
        ):
            raise ValueError(
                "Clarification requires unique questions and an empty Brief."
            )
        return self


class Clarification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: PositiveInt
    answers: dict[str, AnswerText] = Field(default_factory=dict, max_length=4)
    skip: bool = False

    @model_validator(mode="after")
    def validate_reply(self) -> "Clarification":
        if bool(self.answers) == self.skip:
            raise ValueError("Supply answers or explicitly skip clarification.")
        return self


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: PositiveInt
    decision: Literal["approve", "reject", "edit", "revise"]
    brief_md: BriefText | None = None
    feedback: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_edit(self) -> "Approval":
        if (self.decision == "edit") != (self.brief_md is not None):
            raise ValueError("Editing requires replacement Brief Markdown.")
        if (self.decision == "revise") != (self.feedback is not None):
            raise ValueError("AI revision requires feedback.")
        return self


class BriefRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief_md: BriefText
