"""Optional Live CLOB Adapter backed by LocalVault (hard-gated off for Shadow & Sandbox)."""

from __future__ import annotations

import math
import re
import time
from typing import Any

from polyweather.config import CLOB_BASE, ENGINE_MERGE_SANDBOX, RiskConfig
from polyweather.core.models import SignalCard
from polyweather.data_feeds.station_meta import resolve_http_proxy
from polyweather.storage.vault import LocalVault

_ETH_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _tick_str(tick_size: float) -> str:
    t = float(tick_size or 0.001)
    if abs(t - 0.1) < 1e-6:
        return "0.1"
    if abs(t - 0.01) < 1e-6:
        return "0.01"
    if abs(t - 0.0001) < 1e-6:
        return "0.0001"
    return "0.001"


def _quantize_price(price: float, tick_size: float) -> float:
    tick = float(_tick_str(tick_size))
    q = round(round(float(price) / tick) * tick, 4)
    return max(tick, min(round(1.0 - tick, 4), q))


def _quantize_taker_size(target_shares: float, price: float, max_trade_usd: float) -> tuple[float, float]:
    """Quantize BUY size so makerAmount (size * price) is exact to 2 decimals within max_trade_usd."""
    cost_usd = round(float(target_shares) * float(price), 2)
    if cost_usd > max_trade_usd + 1e-9:
        cost_usd = math.floor((max_trade_usd + 1e-9) * 100.0) / 100.0
    if cost_usd <= 0.0:
        return 0.0, 0.0
    size = round(cost_usd / float(price), 4)
    # Adjust if floating rounding makes size * price differ from 2-decimal cost_usd
    if abs(round(size * float(price), 2) - round(size * float(price), 6)) > 1e-6:
        for delta in (0.0, -0.01, 0.01, -0.02, 0.02):
            cand_cost = round(cost_usd + delta, 2)
            if cand_cost <= 0.0 or cand_cost > max_trade_usd + 1e-9:
                continue
            cand_sz = round(cand_cost / float(price), 4)
            if abs(cand_sz * float(price) - cand_cost) < 1e-6:
                return cand_sz, cand_cost
    return size, cost_usd


class LiveClobAdapter:
    """Thin wrapper around py_clob_client with strict safety interlocks."""

    def __init__(self, vault: LocalVault) -> None:
        self.vault = vault
        self._client: Any | None = None
        self._creds: Any | None = None
        self._creds_key: tuple[str, str | None, int] | None = None
        self._sig_type: int = 0
        self._funder: str | None = None
        self._applied_proxy: str | None = None

    def _apply_proxy_best_effort(self, proxy_url: str) -> None:
        try:
            resolved = resolve_http_proxy(proxy_url)
            if not resolved or resolved == self._applied_proxy:
                return
            import httpx
            from py_clob_client.http_helpers import helpers as clob_http_helpers

            old_client = getattr(clob_http_helpers, "_http_client", None)
            clob_http_helpers._http_client = httpx.Client(
                http2=True,
                proxy=resolved,
                trust_env=False,
            )
            self._applied_proxy = resolved
            if old_client is not None and hasattr(old_client, "close"):
                try:
                    old_client.close()
                except Exception:
                    pass
        except Exception:
            pass

    def reload_credentials(self) -> None:
        """Reset cached CLOB client and API credentials."""
        self._client = None
        self._creds = None
        self._creds_key = None
        self._sig_type = 0
        self._funder = None

    def _build_client(self) -> tuple[Any | None, str]:
        try:
            creds = self.vault.load_credentials()
        except Exception as exc:
            return None, f"读取加密保险箱失败: {exc}"

        if not creds or not creds.get("private_key"):
            return None, "尚未在本地保险箱配置 Polymarket 私钥"

        pk = str(creds["private_key"]).strip()
        try:
            sig_type = int(creds.get("signature_type", 0))
        except (TypeError, ValueError):
            return None, "signature_type 格式无效"

        if sig_type not in (0, 1, 2):
            return None, f"不支持的 signature_type: {sig_type} (仅支持 0/1/2)"

        raw_funder = str(creds.get("funder_address", "")).strip()
        if sig_type == 0:
            funder: str | None = None
        else:
            if not _ETH_ADDR_RE.match(raw_funder):
                return None, "signature_type 为 1 或 2 时必须配置有效的 0x 40位 hex funder_address"
            funder = raw_funder

        cache_key = (pk, funder, sig_type)
        if self._client is not None and self._creds_key == cache_key:
            return self._client, ""

        try:
            from py_clob_client.client import ClobClient
        except ModuleNotFoundError as exc:
            if exc.name == "py_clob_client":
                return None, "未安装 py-clob-client，无法启用实盘适配"
            return None, f"py-clob-client 缺少运行依赖 ({exc.name or exc}): {exc}"
        except ImportError as exc:
            return None, f"导入 py-clob-client 依赖失败: {exc}"

        try:
            client = ClobClient(
                CLOB_BASE,
                key=pk,
                chain_id=137,
                signature_type=sig_type,
                funder=funder,
            )
        except Exception as exc:
            return None, f"初始化 ClobClient 失败: {exc}"

        self._client = client
        self._creds = None
        self._creds_key = cache_key
        self._sig_type = sig_type
        self._funder = funder
        return client, ""

    def _ensure_client_and_creds(self) -> tuple[Any | None, Any | None, str]:
        client, err = self._build_client()
        if client is None:
            return None, None, err

        if self._creds is not None:
            return client, self._creds, ""

        try:
            api_creds = client.create_or_derive_api_creds()
        except Exception as exc:
            return None, None, f"派生 API 凭证失败: {exc}"

        if api_creds is None:
            return None, None, "API 凭证派生失败: 返回空凭证"

        api_key = (
            getattr(api_creds, "api_key", "")
            or (api_creds.get("apiKey", "") if isinstance(api_creds, dict) else "")
            or (api_creds.get("api_key", "") if isinstance(api_creds, dict) else "")
        )
        if not str(api_key).strip():
            return None, None, "API 凭证派生失败: api_key 为空"

        try:
            client.set_api_creds(api_creds)
        except Exception as exc:
            return None, None, f"设置 API 凭证失败: {exc}"

        self._creds = api_creds
        return client, api_creds, ""

    def test_connection(self) -> tuple[bool, str]:
        client, api_creds, err = self._ensure_client_and_creds()
        if client is None or api_creds is None:
            return False, err

        api_key = str(
            getattr(api_creds, "api_key", "")
            or (api_creds.get("apiKey", "") if isinstance(api_creds, dict) else "")
            or (api_creds.get("api_key", "") if isinstance(api_creds, dict) else "")
        )
        masked = f"{api_key[:6]}..." if len(api_key) >= 6 else "已派生"

        parts = [f"实盘API凭证连接成功 (API Key: {masked})"]
        warnings: list[str] = []

        if hasattr(client, "get_address"):
            try:
                signer = client.get_address()
                if signer:
                    parts.append(f"Signer: {signer}")
            except Exception:
                pass

        parts.append(f"Funder: {self._funder or 'EOA(None)'} (sig_type={self._sig_type})")

        if hasattr(client, "get_closed_only_mode"):
            try:
                closed_resp = client.get_closed_only_mode()
                closed_only = (
                    bool(closed_resp.get("closed_only"))
                    if isinstance(closed_resp, dict)
                    else bool(closed_resp)
                )
                if closed_only:
                    warnings.append("⚠️ 账户处于仅平仓模式 (closed_only=True)")
            except Exception as exc:
                warnings.append(f"closed_only检查异常: {exc}")

        if hasattr(client, "get_balance_allowance"):
            try:
                from py_clob_client.clob_types import AssetType, BalanceAllowanceParams

                bal_resp = client.get_balance_allowance(
                    BalanceAllowanceParams(
                        asset_type=AssetType.COLLATERAL,
                        signature_type=self._sig_type,
                    )
                )
                if isinstance(bal_resp, dict):
                    raw_bal = int(float(bal_resp.get("balance", 0) or 0))
                    usdc_bal = raw_bal / 1e6
                    raw_allow = bal_resp.get("allowance")
                    if raw_allow is None and isinstance(bal_resp.get("allowances"), dict):
                        allow_vals = [int(float(v or 0)) for v in bal_resp["allowances"].values()]
                        raw_allow = max(allow_vals) if allow_vals else 0
                    allow_num = int(float(raw_allow or 0))

                    parts.append(f"USDC.e余额: ${usdc_bal:.2f}")
                    if raw_bal <= 0:
                        warnings.append("⚠️ USDC.e 余额为 $0.00，无法下单")
                    if allow_num <= 0:
                        warnings.append("⚠️ USDC.e 授权额度 (allowance) 为 0，需先授权交易所合约")
            except Exception as exc:
                warnings.append(f"余额/授权查询异常: {exc}")

        if warnings:
            parts.append(" | ".join(warnings))
        return True, " | ".join(parts)

    def place_live_order(self, signal: SignalCard, cfg: RiskConfig) -> tuple[bool, str]:
        if cfg.trading_mode != "LIVE":
            return False, "当前处于模拟盘模式 (SHADOW)，已拒绝实盘下单"
        if cfg.kill_switch_tripped:
            return False, f"全局急停中 ({cfg.kill_switch_reason})，已拒绝实盘下单"
        if signal.engine == ENGINE_MERGE_SANDBOX:
            return False, "引擎三 (双边MERGE沙盒) 永久禁止实盘自动下单"
        if signal.grade == "SANDBOX":
            return False, "沙盒 (SANDBOX) 信号永久禁止实盘自动下单"
        if signal.side not in ("YES", "NO"):
            return False, f"不支持的实盘方向 {signal.side}"
        if signal.order_type not in ("MAKER", "TAKER"):
            return False, f"不支持的实盘订单类型 {signal.order_type}"
        if signal.rejected_reason:
            return False, f"信号已被风控拦截: {signal.rejected_reason}"
        if not (0.0 < float(signal.limit_price) < 1.0):
            return False, f"无效限价 {signal.limit_price}"
        req_min = max(float(cfg.min_order_shares), float(signal.order_min_size or 0.0))
        if float(signal.target_shares) < req_min - 1e-6:
            return False, f"下单份数低于 Polymarket 最低要求 ({req_min:.0f} 份)"
        if float(signal.est_cost_usd) > float(cfg.max_trade_usd) + 1e-6:
            return False, f"单笔金额 ${signal.est_cost_usd:.2f} 超出风控上限 ${cfg.max_trade_usd:.2f}"

        self._apply_proxy_best_effort(str(getattr(cfg, "proxy_url", "") or ""))
        client, _, err = self._ensure_client_and_creds()
        if client is None:
            return False, err

        try:
            from py_clob_client.clob_types import (
                OrderArgs,
                OrderType,
                PartialCreateOrderOptions,
            )
            from py_clob_client.order_builder.constants import BUY

            tick_s = _tick_str(signal.tick_size)
            limit_px = _quantize_price(signal.limit_price, float(tick_s))
            options = PartialCreateOrderOptions(
                tick_size=tick_s,
                neg_risk=bool(signal.neg_risk),
            )

            if signal.order_type == "MAKER":
                maker_size = round(float(signal.target_shares), 2)
                actual_cost = round(maker_size * limit_px, 4)
                if not (0.0 < actual_cost <= float(cfg.max_trade_usd) + 1e-6):
                    return (
                        False,
                        f"挂单量化后金额 ${actual_cost:.4f} 超出风控上限 ${cfg.max_trade_usd:.2f} 或无效",
                    )
                expiration = int(time.time()) + 60 + int(cfg.e2_order_ttl_sec)
                order_args = OrderArgs(
                    token_id=signal.token_id,
                    price=limit_px,
                    size=maker_size,
                    side=BUY,
                    expiration=expiration,
                )
                signed = client.create_order(order_args, options=options)
                resp = client.post_order(signed, OrderType.GTD, post_only=True)
            else:
                q_size, q_cost = _quantize_taker_size(
                    signal.target_shares,
                    limit_px,
                    cfg.max_trade_usd,
                )
                if q_size <= 0.0 or q_cost <= 0.0:
                    return False, "吃单份数量化后为 0"
                if q_size < req_min - 1e-6:
                    return False, f"吃单量化后份数 ({q_size:.4f}) 低于最低要求 ({req_min:.0f} 份)"
                if hasattr(client, "create_market_order"):
                    from py_clob_client.clob_types import MarketOrderArgs

                    mkt_args = MarketOrderArgs(
                        token_id=signal.token_id,
                        amount=q_cost,
                        side=BUY,
                        price=limit_px,
                        order_type=OrderType.FOK,
                    )
                    signed = client.create_market_order(mkt_args, options=options)
                else:
                    order_args = OrderArgs(
                        token_id=signal.token_id,
                        price=limit_px,
                        size=q_size,
                        side=BUY,
                    )
                    signed = client.create_order(order_args, options=options)
                resp = client.post_order(signed, OrderType.FOK)

            if not isinstance(resp, dict):
                return False, f"CLOB 返回格式异常: {resp!r}"
            if resp.get("success") is False or resp.get("errorMsg"):
                err_msg = resp.get("errorMsg") or resp.get("error") or str(resp)
                return False, f"CLOB 拒单: {err_msg}"
            order_id = resp.get("orderID") or resp.get("id")
            if not order_id:
                return False, f"CLOB 未返回有效 orderID: {resp}"

            return True, f"实盘订单已提交 (orderID: {order_id})"
        except Exception as exc:
            return False, f"实盘下单异常: {exc}"

    def cancel_all(self) -> tuple[bool, str]:
        client, _, err = self._ensure_client_and_creds()
        if client is None:
            return False, err
        try:
            resp = client.cancel_all()
            return True, f"已请求全撤实盘挂单: {resp}"
        except Exception as exc:
            return False, f"全撤实盘挂单异常: {exc}"

    def cancel_order(self, order_id: str) -> tuple[bool, str]:
        oid = str(order_id or "").strip()
        if not oid:
            return False, "order_id 不能为空"
        client, _, err = self._ensure_client_and_creds()
        if client is None:
            return False, err
        try:
            resp = client.cancel(oid)
            return True, f"已请求撤单 {oid}: {resp}"
        except Exception as exc:
            return False, f"撤单 {oid} 异常: {exc}"

    def get_open_orders(self) -> list[dict[str, Any]]:
        client, _, err = self._ensure_client_and_creds()
        if client is None:
            return []
        try:
            resp = client.get_orders()
            if isinstance(resp, list):
                return [item for item in resp if isinstance(item, dict)]
            if isinstance(resp, dict) and isinstance(resp.get("data"), list):
                return [item for item in resp["data"] if isinstance(item, dict)]
            return []
        except Exception:
            return []
