from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.dkp.domain import MIN_CONTRIBUTION


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EvidenceImage(StrictModel):
    image_id: str
    telegram_file_id: str
    telegram_file_unique_id: str
    local_path: str
    media_group_id: str | None = None


class ExistingStudent(StrictModel):
    submission_id: str
    nickname: str = Field(description="Compare with Unicode NFKC + casefold; letter case is not identity.")
    status: str


class VerificationContext(StrictModel):
    submission_id: str
    telegram_user_id: int
    telegram_username: str | None
    telegram_binding_active: bool = True
    current_bound_main: str | None = Field(
        default=None, description="Compare with recipient_main using Unicode NFKC + casefold.",
    )
    recipient_main: str = Field(description="Recipient main; comparisons ignore letter case using NFKC + casefold.")
    submitted_at: str
    submission_period: str
    active_period: str
    submission_period_start: str = ""
    submission_period_end: str = ""
    active_period_start: str = ""
    # Set only when closure is established, not merely because the active period changed.
    submission_period_closed: bool = False
    submission_dkp_roster: list[str] | None = None
    current_dkp_roster: list[str]
    students: list[str] = Field(description="Original submitted spellings; compare using Unicode NFKC + casefold.")
    images: list[EvidenceImage]
    existing_students: list[ExistingStudent]
    clan_name: Literal["BlackWood"] = "BlackWood"
    minimum_contribution: Literal[10000] = MIN_CONTRIBUTION
    nickname_comparison: Literal["unicode_nfkc_casefold"] = Field(
        default="unicode_nfkc_casefold",
        description="All main/student names, including screenshot evidence, use NFKC + casefold comparison.",
    )


class StudentVerification(StrictModel):
    nickname: str = Field(
        description="Use the submitted spelling. Case-only variants identify the same student under NFKC + casefold.",
    )
    found_in_clan_screenshot: bool = Field(
        description="The student's name is visible on a clan roster; compare names without letter case.",
    )
    clan_confirmed: bool
    found_in_contribution_screenshot: bool = Field(
        description="The same student's name is visible on a contribution screenshot; letter case is ignored.",
    )
    cycle_contribution: int | None = Field(default=None, ge=0)
    total_contribution: int | None = Field(default=None, ge=0)
    contribution_valid: bool
    is_current_dkp_main: bool = Field(description="Membership in current_dkp_roster using NFKC + casefold.")
    duplicate: bool = Field(description="Previous claim for the normalized nickname, independent of letter case.")
    result: Literal["pass", "review", "fail"]
    comment: str = Field(max_length=3000)
    clan_screenshot_ids: list[str] = Field(default_factory=list)
    contribution_screenshot_ids: list[str] = Field(default_factory=list)


class VerificationResult(StrictModel):
    submission_id: str
    recipient_main: str = Field(
        description="Use the context spelling; identity comparisons accept case-only variants via NFKC + casefold.",
    )
    recipient_eligible: bool = Field(
        description="Recipient is in both rosters using NFKC + casefold; case alone cannot make them ineligible.",
    )
    students: list[StudentVerification]
