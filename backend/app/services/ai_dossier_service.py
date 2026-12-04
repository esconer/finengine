"""
AI Dossier & Prompt Engineering Service for Indian Equities.
Provides institutional initiation coverage memos, forensic audit prompts,
earnings concall summaries, and token-dense LLM contexts via bfinance.ai.
"""

import asyncio
from typing import Any, Dict, Literal, Optional, Union

import bfinance as bf
from app.config import settings
from app.services.cache_service import _safe_provider_message
from app.services.data_service import canonical_ticker
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

_DOSSIER_TIMEOUT_SECONDS = max(30.0, float(getattr(settings, "yfinance_timeout", 30) or 30))


def _normalize(ticker: str) -> str:
    """Normalize ticker to standard Indian format (.NS default)."""
    cleaned = str(ticker or "").strip()
    if not cleaned:
        raise ValueError("Ticker symbol is required")
    return canonical_ticker(cleaned)


async def _to_thread(func, *args, **kwargs):
    return await asyncio.wait_for(
        asyncio.to_thread(func, *args, **kwargs),
        timeout=_DOSSIER_TIMEOUT_SECONDS,
    )


class AIDossierService:
    """AI Context & Prompt Generation Engine for LLM workflows."""

    def __init__(self):
        pass

    async def get_ai_dossier(
        self,
        ticker: str,
        format: Literal["markdown", "json"] = "markdown",
    ) -> Union[str, Dict[str, Any]]:
        """
        Generate complete AI-ready financial dossier for LLMs (Markdown string or structured JSON).
        """
        if format not in ("markdown", "json"):
            raise ValueError("format must be 'markdown' or 'json'")
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            return t.to_ai_context(format=format)

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except asyncio.TimeoutError as e:
            logger.error("Timed out building AI dossier for %s", norm_ticker)
            raise RuntimeError(f"Timed out generating AI dossier for {norm_ticker}") from e
        except Exception as e:
            safe_msg = _safe_provider_message(e)
            logger.error("Error building AI dossier for %s: %s", norm_ticker, safe_msg)
            raise RuntimeError(f"Failed to generate AI dossier for {norm_ticker}: {safe_msg}") from e

    async def get_investment_memo_prompt(
        self,
        ticker: str,
        custom_instructions: str = "",
    ) -> str:
        """
        Generate a ready-to-run initiation coverage investment memo prompt for LLMs.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            return t.to_investment_memo_prompt(custom_instructions=custom_instructions)

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except asyncio.TimeoutError as e:
            logger.error("Timed out generating investment memo prompt for %s", norm_ticker)
            raise RuntimeError(f"Timed out creating investment memo prompt for {norm_ticker}") from e
        except Exception as e:
            safe_msg = _safe_provider_message(e)
            logger.error("Error generating investment memo prompt for %s: %s", norm_ticker, safe_msg)
            raise RuntimeError(f"Failed to create investment memo prompt: {safe_msg}") from e

    async def get_forensic_audit_prompt(self, ticker: str) -> str:
        """
        Generate a forensic accounting audit prompt to detect anomalies and accounting red flags.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            return t.to_forensic_audit_prompt()

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except asyncio.TimeoutError as e:
            logger.error("Timed out generating forensic audit prompt for %s", norm_ticker)
            raise RuntimeError(f"Timed out creating forensic audit prompt for {norm_ticker}") from e
        except Exception as e:
            safe_msg = _safe_provider_message(e)
            logger.error("Error generating forensic audit prompt for %s: %s", norm_ticker, safe_msg)
            raise RuntimeError(f"Failed to create forensic audit prompt: {safe_msg}") from e

    async def get_concall_prompt(self, ticker: str) -> str:
        """
        Generate earnings conference call takeaways and forward guidance prompt for LLMs.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            return t.to_concall_analyst_prompt()

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except asyncio.TimeoutError as e:
            logger.error("Timed out generating concall prompt for %s", norm_ticker)
            raise RuntimeError(f"Timed out creating concall prompt for {norm_ticker}") from e
        except Exception as e:
            safe_msg = _safe_provider_message(e)
            logger.error("Error generating concall prompt for %s: %s", norm_ticker, safe_msg)
            raise RuntimeError(f"Failed to create concall prompt: {safe_msg}") from e


_ai_dossier_service: Optional[AIDossierService] = None


def get_ai_dossier_service() -> AIDossierService:
    global _ai_dossier_service
    if _ai_dossier_service is None:
        _ai_dossier_service = AIDossierService()
    return _ai_dossier_service
