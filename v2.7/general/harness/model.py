"""Host-only transport. Model and destination are intentionally not selectable."""

import gzip
import os
import time
from pathlib import Path

import httpx

from .ledger import UNIT, Stop, digest, encode

MODEL = "deepseek-flash"
URL = "https://api.deepseek.com"
KEY_FILE = (
    Path(__file__).resolve().parents[2] / "SWE-bench-Live/comparison/deepseek.env"
)


def client():
    key = os.getenv("DEEPSEEK_API_KEY")
    if not key:
        from dotenv import dotenv_values

        key = dotenv_values(KEY_FILE, interpolate=False).get("DEEPSEEK_API_KEY")
    if not key or not key.strip():
        raise RuntimeError("Set DEEPSEEK_API_KEY on the host")
    return httpx.Client(
        headers={
            "Authorization": "Bearer " + key.strip(),
            "Content-Type": "application/json",
        },
        trust_env=False,
        timeout=20,
        follow_redirects=False,
    )


def balance_notice(http, n):
    """Read only availability. Never log account balances or add funds."""
    import warnings
    from decimal import Decimal, InvalidOperation

    try:
        r = http.get(URL + "/user/balance")
        r.raise_for_status()
        value = r.json()
        if value.get("is_available") is False:
            raise RuntimeError("DeepSeek reports no available funds. No tasks started.")
        cny = [
            Decimal(entry["total_balance"])
            for entry in value.get("balance_infos", [])
            if entry["currency"] == "CNY"
        ]
        if cny and sum(cny) < n * 3:
            warnings.warn(
                "DeepSeek balance may not cover this batch at full cost; HTTP 402 will seal the current patch.",
                stacklevel=2,
            )
    except (httpx.HTTPError, ValueError, KeyError, InvalidOperation, TypeError):
        warnings.warn(
            "Balance could not be verified. Per-task accounting remains active.",
            stacklevel=2,
        )


def preflight(tasks=0):
    with client() as c:
        if tasks:
            balance_notice(c, tasks)
        response = c.get(URL + "/models")
        response.raise_for_status()
        for spec in response.json()["data"]:
            if spec["id"] == MODEL and "high" in spec["effort"]["supported_levels"]:
                return spec
    raise RuntimeError("deepseek-flash high unavailable")


class Flash:
    def __init__(self, ledger, http):
        self.ledger = ledger
        self.http = http
        self.n = 0
        self.calls_dir = ledger.folder / "calls"
        self.calls_dir.mkdir(exist_ok=True)

    def call(self, role, messages, tools, *, desired=65536, keep=0):
        l = self.ledger
        ranking = role == "rerank"
        body = dict(model=MODEL, messages=messages, stream=False, max_tokens=desired)
        if ranking:
            if tools or desired != 512 or keep != UNIT:
                raise ValueError("Reranking must be read-only and bounded")
            body.update(
                thinking={"type": "disabled"}, response_format={"type": "json_object"}
            )
        else:
            body.update(
                thinking={"type": "enabled"}, reasoning_effort="high", top_p=0.95
            )
            if tools:
                body["tools"] = tools
        # Per-message slack for the provider's tool formatting.
        cap, reserved = l.offer(
            len(encode(body)) + len(messages) * 96,
            desired,
            keep,
            minimum=512 if ranking else 1024,
        )
        if ranking and reserved > 8_000_000:
            raise Stop("budget")
        body["max_tokens"] = cap
        raw = encode(body)
        self.n += 1
        stem = f"{self.n:03}-{role}"
        (self.calls_dir / (stem + ".request.json.gz")).write_bytes(
            gzip.compress(raw, compresslevel=2)
        )
        l.hold(reserved)
        l.event(
            "request",
            key=stem,
            role=role,
            sha256=digest(raw),
            cap=cap,
            hold_ticks=reserved,
        )
        start = time.time()
        attempts = 1 if ranking else 4
        for tries in range(attempts):
            remaining = l.left - 110
            if remaining < 5:
                l.held -= reserved
                l.snapshot()
                raise Stop("time")
            try:
                response = self.http.post(
                    URL + "/chat/completions",
                    content=raw,
                    timeout=httpx.Timeout(
                        min(20 if ranking else 550, remaining),
                        connect=min(5 if ranking else 25, remaining),
                    ),
                )
            except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout) as e:
                l.event(
                    "connection_failed",
                    key=stem,
                    attempt=tries + 1,
                    reason=type(e).__name__,
                )
                if tries + 1 == attempts:
                    l.held -= reserved
                    l.snapshot()
                    raise Stop("connection_failed")
                time.sleep(2**tries)
                continue
            except httpx.HTTPError as e:
                l.unknown += 1
                l.snapshot()
                l.event("transport_unknown", key=stem, reason=type(e).__name__)
                raise Stop("unconfirmed_request") from None
            if response.status_code == 429 and tries + 1 < attempts:
                l.event("rate_limit", key=stem, attempt=tries + 1)
                time.sleep(2 ** (tries + 1))
                continue
            break
        end = time.time()
        if not response.is_success:
            l.event("api_error", key=stem, http=response.status_code)
            if 400 <= response.status_code < 500:
                l.held -= reserved
            else:
                l.unknown += 1
            l.snapshot()
            raise Stop("api_" + str(response.status_code))
        (self.calls_dir / (stem + ".response.json.gz")).write_bytes(
            gzip.compress(response.content)
        )
        try:
            data = response.json()
            usage = data["usage"]
            choice = data["choices"][0]
            msg = choice["message"]
            if (
                not isinstance(msg, dict)
                or not data.get("model")
                or not choice.get("finish_reason")
            ):
                raise ValueError("missing response fields")
            l.close(reserved, usage, start, end)
        except (ValueError, KeyError, TypeError, IndexError):
            if ranking:
                l.event("invalid_receipt", key=stem)
            l.unknown += 1
            l.snapshot()
            raise Stop("invalid_receipt") from None
        l.event(
            "response",
            key=stem,
            role=role,
            model=data["model"],
            finish=choice["finish_reason"],
            seconds=round(end - start, 2),
            start=start,
            end=end,
            usage=usage,
            peak=l.spent / UNIT,
        )
        if data["model"] != MODEL:
            raise Stop("model_mismatch")
        return {
            k: v
            for k, v in msg.items()
            if k in ("role", "content", "reasoning_content", "tool_calls")
        }, choice["finish_reason"]
