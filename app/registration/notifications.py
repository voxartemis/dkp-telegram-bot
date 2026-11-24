"""Durable registration delivery, independent of DKP agent reports."""

import asyncio
import logging
import time

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from app.modules.dkp.domain import normalize_nickname
from app.registration.handlers import decision_buttons, registration_card
from app.telegram.menu import main_menu_for

logger = logging.getLogger(__name__)


class RegistrationNotifier:
    def __init__(self, service, bot):
        self.service = service
        self.bot = bot
        self._retry_at = 0.0

    async def flush(self):
        if time.monotonic() < self._retry_at:
            return
        for item in await self.service.due_notifications(limit=20):
            # Reload before delivery: a decision may have retired a queued card.
            request = await self.service.get_request(item.request_id)
            if request is None:
                await self.service.mark_failed(item.id, "MissingRegistration", permanent=True)
                continue
            if item.kind == "admin_request":
                if item.chat_id not in self.service.admin_ids or request.status != "pending":
                    await self.service.mark_sent(item.id)
                    continue
                text, markup = registration_card(request), decision_buttons(request.id)
            else:
                if request.status == "approved":
                    user = request.user
                    if (not user.active or not user.main_character
                            or normalize_nickname(user.main_character) != request.normalized_main):
                        await self.service.mark_sent(item.id)
                        continue
                    text = (f"Регистрация подтверждена. Ваша основа: {request.requested_main}.\n"
                            "Теперь можно пользоваться меню бота. Участие в DKP зависит от состава текущего месяца.")
                else:
                    text = (f"Заявка на регистрацию основы {request.requested_main} отклонена КЛ.\n"
                            "Проверьте ник и подайте заявку заново кнопкой «Регистрация» "
                            "или уточните причину у КЛ.")
                markup = await main_menu_for(self.service.repository, item.chat_id, admin_ids=self.service.admin_ids)
            # Removal may cancel a notification after due_notifications() returned
            # its batch. Do not send a stale approval or admin request card.
            if not await self.service.notification_pending(item.id):
                continue
            try:
                await self.bot.send_message(item.chat_id, text, reply_markup=markup, parse_mode=None)
            except TelegramRetryAfter as exc:
                await self.service.mark_failed(item.id, type(exc).__name__, retry_after=exc.retry_after)
                # Respect Telegram's global rate limit as well as this item's backoff.
                self._retry_at = time.monotonic() + max(1, exc.retry_after)
                return
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                await self.service.mark_failed(item.id, type(exc).__name__, permanent=True)
                logger.warning("Registration delivery unavailable: request_id=%s error=%s",
                               request.id, type(exc).__name__)
            except TelegramAPIError as exc:
                await self.service.mark_failed(item.id, type(exc).__name__,
                                               retry_after=min(3600, 15 * 2 ** min(item.attempts, 8)))
                logger.warning("Registration delivery retry: request_id=%s error=%s",
                               request.id, type(exc).__name__)
            else:
                # Telegram has no sendMessage idempotency token: a lost response
                # may duplicate a card, but decision transactions are idempotent.
                await self.service.mark_sent(item.id)

    async def run(self):
        while True:
            try:
                await self.flush()
            except Exception as exc:
                logger.error("Registration delivery loop failed: %s", type(exc).__name__)
            await asyncio.sleep(5)
