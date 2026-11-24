"""Deterministic checks around untrusted, structured vision output."""

from collections import Counter

from app.integrations.agents.adapters import AgentAdapter
from app.integrations.agents.schemas import VerificationContext, VerificationResult
from app.modules.dkp.domain import MIN_CONTRIBUTION, normalize_nickname

DISPUTED_COMMENT_PREFIX = "Исходное заключение агента (спорное, не установленный факт): "


class InvalidAgentResult(ValueError):
    pass


class AgentVerificationService:
    def __init__(self, adapter: AgentAdapter):
        self.adapter = adapter

    async def verify(self, context: VerificationContext) -> VerificationResult:
        return self.validate(context, await self.adapter.verify(context))

    @staticmethod
    def validate(context: VerificationContext, result: VerificationResult) -> VerificationResult:
        if result.submission_id != context.submission_id:
            raise InvalidAgentResult("Ответ агента относится к другой заявке.")
        if normalize_nickname(result.recipient_main) != normalize_nickname(context.recipient_main):
            raise InvalidAgentResult("Получатель в ответе агента не совпадает с заявкой.")
        expected = Counter(normalize_nickname(name) for name in context.students)
        actual = Counter(normalize_nickname(item.nickname) for item in result.students)
        if expected != actual or any(count != 1 for count in actual.values()):
            raise InvalidAgentResult("Агент должен вернуть каждого ученика ровно один раз.")

        current_roster = {normalize_nickname(name) for name in context.current_dkp_roster}
        # Older exported contexts have one roster. New workers supply both and
        # never substitute the submission roster for the final current check.
        submission_roster = {normalize_nickname(name) for name in (
            context.submission_dkp_roster if context.submission_dkp_roster is not None
            else context.current_dkp_roster
        )}
        recipient_key = normalize_nickname(context.recipient_main)
        current_eligible = recipient_key in current_roster
        submission_eligible = recipient_key in submission_roster
        eligible = current_eligible and submission_eligible
        images = {item.image_id for item in context.images}
        occupied = {}
        for record in context.existing_students:
            if record.submission_id == context.submission_id:
                continue
            if record.status in {"approved", "Подтверждено"}:
                occupied[normalize_nickname(record.nickname)] = "Ученик уже был подтверждён ранее"
            elif record.status in {"pending", "На проверке"}:
                occupied.setdefault(normalize_nickname(record.nickname), "Есть другая активная заявка: дубль в очереди")
        originals = {normalize_nickname(name): name for name in context.students}
        checked = []
        for item in result.students:
            key = normalize_nickname(item.nickname)
            references = set(item.clan_screenshot_ids + item.contribution_screenshot_ids)
            if not references <= images:
                raise InvalidAgentResult("Агент сослался на изображение вне заявки.")
            reasons = []
            hard_fail = False
            if not context.telegram_binding_active or (
                context.current_bound_main is not None and
                normalize_nickname(context.current_bound_main) != normalize_nickname(context.recipient_main)
            ):
                reasons.append("Привязка Telegram изменена или отключена после подачи; получатель требует ручной сверки")
            if context.submission_period_closed:
                reasons.append("Исходный период закрыт; требуется ручной разбор без переноса даты начисления")
            if (
                context.submission_period != context.active_period or
                context.submission_period_start != context.active_period_start
            ):
                reasons.append(
                    "Смена периода: требуется ручной разбор; "
                    f"заявка {context.submission_period}, текущий период {context.active_period}; "
                    "дата подачи сохраняется, исходный период не переносится"
                )
            is_main = key in current_roster
            was_submission_main = key in submission_roster
            duplicate_reason = occupied.get(key)
            duplicate = duplicate_reason is not None
            values = [value for value in (item.cycle_contribution, item.total_contribution)
                      if value is not None]
            contribution_valid = bool(values) and max(values) >= MIN_CONTRIBUTION
            if not submission_eligible:
                reasons.append("FAIL — получатель не участвует в DKP периода подачи")
                hard_fail = True
            if not current_eligible:
                reasons.append("FAIL — получатель не участвует в текущем DKP-составе при финальной проверке")
                hard_fail = True
            if is_main:
                reasons.append("FAIL — ник входит в текущий список основ DKP")
                hard_fail = True
            if was_submission_main and not is_main:
                reasons.append("FAIL — ник входит в список основ DKP периода подачи")
                hard_fail = True
            if duplicate:
                reasons.append(f"FAIL — {duplicate_reason}")
                hard_fail = True
            if item.found_in_contribution_screenshot and values and not contribution_valid:
                reasons.append(f"FAIL — недостаточный вклад (меньше {MIN_CONTRIBUTION})")
                hard_fail = True
            if not item.found_in_clan_screenshot:
                reasons.append("REVIEW — ученик не найден на предоставленных скриншотах состава клана")
            elif not item.clan_confirmed:
                reasons.append("REVIEW — членство в BlackWood не подтверждено")
            if not item.found_in_contribution_screenshot:
                reasons.append("REVIEW — вклад не найден на предоставленных скриншотах")
            elif not values:
                reasons.append("REVIEW — вклад не удалось надёжно определить")
            if not item.clan_screenshot_ids or not item.contribution_screenshot_ids:
                reasons.append("Не указаны изображения состава и вклада")
            if eligible and not result.recipient_eligible:
                reasons.append("Агент оспаривает принадлежность получателя к DKP-составу")
            if item.is_current_dkp_main != is_main or item.duplicate != duplicate:
                reasons.append("Данные агента о составе или дублях требуют сверки")
            if item.contribution_valid != contribution_valid:
                reasons.append("Оценка вклада агента не совпадает с указанными числами")
            # Only a rejection established by the deterministic checks is final
            # enough for FAIL. The agent's verdict alone is not evidence. This
            # also handles old checkpoints whose false duplicate flag was already
            # corrected while their unsubstantiated FAIL was retained.
            unsupported_agent_failure = item.result == "fail" and not hard_fail
            status = "fail" if hard_fail else (
                "review" if reasons or item.result in {"review", "fail"} else "pass"
            )
            # Revalidating a saved checkpoint must not multiply the same warning.
            # A quoted, disputed claim is not a finding already established by
            # the service. In particular it must not hide a later real duplicate.
            previous_findings = item.comment.split(DISPUTED_COMMENT_PREFIX, 1)[0]
            additions = [reason for reason in reasons if reason not in previous_findings]
            if unsupported_agent_failure:
                comment = "\n".join(filter(None, [
                    "REVIEW — исходный отказ агента не был подтверждён проверками; "
                    "требуется ручной разбор.",
                    "; ".join(reasons),
                    f"{DISPUTED_COMMENT_PREFIX}{item.comment}",
                ]))[:3000]
            else:
                # Put new findings first so a long agent comment cannot hide
                # them. A later proven rejection precedes earlier review notes.
                comment = "; ".join(filter(None, [*additions, item.comment]))[:3000]
            checked.append(item.model_copy(update={
                "nickname": originals[key],
                "is_current_dkp_main": is_main,
                "duplicate": duplicate,
                "contribution_valid": contribution_valid,
                "result": status,
                "comment": comment,
            }))
        return VerificationResult(
            submission_id=context.submission_id,
            recipient_main=context.recipient_main,
            recipient_eligible=eligible,
            students=checked,
        )
