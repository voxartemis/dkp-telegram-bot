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
    nickname: str
    status: str


class VerificationContext(StrictModel):
    submission_id: str
    telegram_user_id: int
    telegram_username: str | None
    telegram_binding_active: bool = True
    current_bound_main: str | None = None
    recipient_main: str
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
    students: list[str]
    images: list[EvidenceImage]
    existing_students: list[ExistingStudent]
    clan_name: Literal["BlackWood"] = "BlackWood"
    minimum_contribution: Literal[10000] = MIN_CONTRIBUTION


class StudentVerification(StrictModel):
    nickname: str
    found_in_clan_screenshot: bool
    clan_confirmed: bool
    found_in_contribution_screenshot: bool
    cycle_contribution: int | None = Field(default=None, ge=0)
    total_contribution: int | None = Field(default=None, ge=0)
    contribution_valid: bool
    is_current_dkp_main: bool
    duplicate: bool
    result: Literal["pass", "review", "fail"]
    comment: str = Field(max_length=3000)
    clan_screenshot_ids: list[str] = Field(default_factory=list)
    contribution_screenshot_ids: list[str] = Field(default_factory=list)


class VerificationResult(StrictModel):
    submission_id: str
    recipient_main: str
    recipient_eligible: bool
    students: list[StudentVerification]
