"""Zero-trust asynchronous webhook notification service for Discord and Telegram."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import logging
import os
import re
from typing import Any
import httpx

from app.core.execution_guard import assert_safe_execution_mode

logger = logging.getLogger(__name__)


_NOTIFY_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alphatrade_notify")


def _redact_secrets(text: str, *secrets: str | None) -> str:
  cleaned = re.sub(r"bot[0-9A-Za-z_:-]+", "bot[REDACTED]", str(text))
  cleaned = re.sub(r"https://discord(?:app)?\.com/api/webhooks/\S+", "https://discord.com/api/webhooks/[REDACTED]", cleaned)
  for sec in secrets:
    if sec:
      cleaned = cleaned.replace(sec, "[REDACTED]")
  return cleaned


class WebhookNotificationService:
  """Dispatches trading events, risk alerts, and daily EOD summaries via Discord & Telegram.

  Enforces fail-safe delivery: notification dispatch is asynchronous and errors never impede order execution.
  """

  def __init__(
      self,
      discord_webhook_url: str | None = None,
      telegram_bot_token: str | None = None,
      telegram_chat_id: str | None = None,
      slack_webhook_url: str | None = None,
      generic_webhook_url: str | None = None,
  ):
    assert_safe_execution_mode()
    self.discord_webhook_url = discord_webhook_url or os.environ.get("DISCORD_WEBHOOK_URL")
    self.telegram_bot_token = telegram_bot_token or os.environ.get("TELEGRAM_BOT_TOKEN")
    self.telegram_chat_id = telegram_chat_id or os.environ.get("TELEGRAM_CHAT_ID")
    self.slack_webhook_url = slack_webhook_url or os.environ.get("SLACK_WEBHOOK_URL")
    self.generic_webhook_url = generic_webhook_url or os.environ.get("ALPHATRADE_ALERT_WEBHOOK_URL")

  @property
  def is_configured(self) -> bool:
    has_discord = bool(self.discord_webhook_url and self.discord_webhook_url.startswith("http"))
    has_telegram = bool(self.telegram_bot_token and self.telegram_chat_id)
    has_slack = bool(self.slack_webhook_url and self.slack_webhook_url.startswith("http"))
    has_generic = bool(self.generic_webhook_url and self.generic_webhook_url.startswith("http"))
    return has_discord or has_telegram or has_slack or has_generic

  def format_order_fill_message(
      self,
      symbol: str,
      side: str,
      quantity: int,
      fill_price: Decimal,
      total_fees: Decimal,
      reason: str | None = None,
  ) -> str:
    """Formats order execution message with exact Decimal arithmetic."""
    direction_emoji = "🟢 BUY" if side.upper() == "BUY" else "🔴 SELL"
    gross_val = (fill_price * Decimal(quantity)).quantize(Decimal("0.01"))
    msg = (
        f"**[PAPER TRADE] {direction_emoji} Fill Executed**\n"
        f"• **Symbol:** `{symbol}`\n"
        f"• **Quantity:** `{quantity}` shares\n"
        f"• **Fill Price:** `₹{fill_price:,.2f}`\n"
        f"• **Gross Turnover:** `₹{gross_val:,.2f}`\n"
        f"• **Statutory Fees:** `₹{total_fees:,.2f}`\n"
    )
    if reason:
      msg += f"• **Reason / Trigger:** `{reason}`\n"
    return msg

  def format_position_exit_message(
      self,
      symbol: str,
      entry_price: Decimal,
      exit_price: Decimal,
      quantity: int,
      net_pnl_inr: Decimal,
      exit_reason: str,
  ) -> str:
    """Formats position exit and realized PnL alert."""
    pnl_emoji = "🟢 PROFIT" if net_pnl_inr >= Decimal("0.00") else "🔴 LOSS"
    return (
        f"**[PAPER POSITION CLOSED] {pnl_emoji}**\n"
        f"• **Symbol:** `{symbol}`\n"
        f"• **Quantity:** `{quantity}` shares\n"
        f"• **Entry Price:** `₹{entry_price:,.2f}`\n"
        f"• **Exit Price:** `₹{exit_price:,.2f}`\n"
        f"• **Net Realized PnL:** `₹{net_pnl_inr:,.2f}`\n"
        f"• **Exit Reason:** `{exit_reason}`\n"
    )

  def format_trailing_stop_message(
      self,
      symbol: str,
      highest_price: Decimal,
      new_stop_price: Decimal,
      trailing_drop_pct: Decimal,
  ) -> str:
    """Formats trailing stop adjustment notification."""
    return (
        f"**[TRAILING STOP UPDATED] 🎯 {symbol}**\n"
        f"• **Peak Session High:** `₹{highest_price:,.2f}`\n"
        f"• **New Ratcheted Stop:** `₹{new_stop_price:,.2f}`\n"
        f"• **Trail Distance:** `{trailing_drop_pct * Decimal('100'):,.2f}%` from peak\n"
        f"• **Intraday Rule:** Stop strictly rises; never loosens.\n"
    )

  def format_kill_switch_message(
      self,
      session_date: str,
      daily_realized_pnl: Decimal,
      loss_limit_inr: Decimal,
  ) -> str:
    """Formats emergency risk limit trip alert."""
    return (
        f"**🚨 [EMERGENCY KILL SWITCH TRIPPED] 🚨**\n"
        f"• **Date:** `{session_date}`\n"
        f"• **Daily Realized Loss:** `₹{abs(daily_realized_pnl):,.2f}`\n"
        f"• **1.5% Loss Budget Threshold:** `₹{loss_limit_inr:,.2f}`\n"
        f"• **Action Taken:** Entry pipeline immediately halted. All open positions locked for 15:00 IST liquidation.\n"
    )

  def format_eod_summary_message(
      self,
      session_date: str,
      starting_capital: Decimal,
      ending_cash: Decimal,
      total_realized_pnl: Decimal,
      total_fees_paid: Decimal,
      trades_count: int,
  ) -> str:
    """Formats end-of-day ledger reconciliation report."""
    pnl_emoji = "📈" if total_realized_pnl >= Decimal("0.00") else "📉"
    net_return_pct = (
        (total_realized_pnl / starting_capital) * Decimal("100")
        if starting_capital > Decimal("0.00")
        else Decimal("0.00")
    ).quantize(Decimal("0.01"))
    return (
        f"**[EOD SESSION REPORT] {pnl_emoji} {session_date}**\n"
        f"• **Starting Capital:** `₹{starting_capital:,.2f}`\n"
        f"• **Ending Cash Balance:** `₹{ending_cash:,.2f}`\n"
        f"• **Closed Trades Today:** `{trades_count}`\n"
        f"• **Net Realized PnL:** `₹{total_realized_pnl:,.2f}` (`{net_return_pct:+,.2f}%`)\n"
        f"• **Total Statutory Taxes & Fees:** `₹{total_fees_paid:,.2f}`\n"
        f"• **Accounting:** Double-entry ledger balanced & reconciled against SQLite.\n"
    )

  def send_alert(
      self,
      title: str,
      message: str,
      severity: str = "INFO",
      details: dict[str, Any] | None = None,
      timeout: float = 3.0,
      background: bool = False,
  ) -> dict[str, bool]:
    """Formats and dispatches structured alerts to configured webhooks."""
    emoji = "ℹ️" if severity == "INFO" else ("⚠️" if severity == "WARNING" else "🚨")
    content = f"{emoji} **[{severity}] {title}**\n{message}"
    if details:
      details_str = "\n".join(f"• **{k}:** `{v}`" for k, v in details.items() if not isinstance(v, dict))
      if details_str:
        content += f"\n\n**Details:**\n{details_str}"
    if background:
      self.send_message_background(content)
      return {"queued": self.is_configured}
    return self.send_message_sync(content, timeout=timeout)

  def send_message_sync(self, content: str, timeout: float = 3.0) -> dict[str, bool]:
    """Synchronously sends message to configured webhooks without raising exceptions."""
    results = {"discord": False, "telegram": False, "slack": False, "webhook": False}
    if not self.is_configured:
      return results

    # 1. Dispatch to Discord
    if self.discord_webhook_url and self.discord_webhook_url.startswith("http"):
      try:
        with httpx.Client(timeout=timeout) as client:
          resp = client.post(self.discord_webhook_url, json={"content": content})
          results["discord"] = (200 <= resp.status_code < 300)
      except Exception as e:
        logger.warning(f"Failed to dispatch Discord webhook: {_redact_secrets(str(e), self.discord_webhook_url)}")

    # 2. Dispatch to Telegram
    if self.telegram_bot_token and self.telegram_chat_id:
      try:
        url = f"https://api.telegram.org/bot{self.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": self.telegram_chat_id,
            "text": content,
            "parse_mode": "Markdown",
        }
        with httpx.Client(timeout=timeout) as client:
          resp = client.post(url, json=payload)
          results["telegram"] = (200 <= resp.status_code < 300)
      except Exception as e:
        logger.warning(f"Failed to dispatch Telegram notification: {_redact_secrets(str(e), self.telegram_bot_token)}")

    # 3. Dispatch to Slack
    if self.slack_webhook_url and self.slack_webhook_url.startswith("http"):
      try:
        with httpx.Client(timeout=timeout) as client:
          resp = client.post(self.slack_webhook_url, json={"text": content})
          results["slack"] = (200 <= resp.status_code < 300)
      except Exception as e:
        logger.warning(f"Failed to dispatch Slack webhook: {_redact_secrets(str(e), self.slack_webhook_url)}")

    # 4. Dispatch to Generic Webhook
    if self.generic_webhook_url and self.generic_webhook_url.startswith("http"):
      try:
        with httpx.Client(timeout=timeout) as client:
          resp = client.post(self.generic_webhook_url, json={"text": content, "content": content})
          results["webhook"] = (200 <= resp.status_code < 300)
      except Exception as e:
        logger.warning(f"Failed to dispatch generic webhook: {_redact_secrets(str(e), self.generic_webhook_url)}")

    return results

  def send_message_background(self, content: str) -> None:
    """Dispatches webhook alert in a bounded thread pool, returning immediately (< 1ms)."""
    if not self.is_configured:
      return
    _NOTIFY_EXECUTOR.submit(self.send_message_sync, content)

  async def send_message_async(self, content: str) -> dict[str, bool]:
    """Asynchronously dispatches message to Discord and Telegram without blocking."""
    return await asyncio.to_thread(self.send_message_sync, content)
