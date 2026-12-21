# -*- coding: utf-8 -*-
"""
倫敦突破 × BingX 模擬倉（VST）自動交易模組  v3（分批停利）
================================================================
規則與回測完全相同（london_confirm.py：2018～2026 年 9 組分批全部通過）：
  • 區間：紐約時間 20:00～01:00 這 5 小時的最高、最低（1 分 K）
  • 區間高度要在 01:00 收盤價的 0.30%～1.60% 之間，否則當天不做
  • 進場：價格碰到「最高 + 0.02%」做多、「最低 − 0.02%」做空，先到先做，一天最多一筆
  • 停損：區間另一側再多 0.02%，但最遠不超過 0.6%
  • 停利（v3）：走到 2.5R 先出一半（交易所掛好的停利單），剩下一半停損移到進場價，跑到紐約 14:00 平倉
    LB_EXIT=fixed 可以切回 v2 的固定停利（LB_RR，預設 1R）
  • 紐約 14:00 還沒觸發就收工；有持倉就市價平倉
  • 紐約週六、週日不做（週五 14:00 一定已經平倉）
  • 每筆風險 = 權益 × 0.5%

回測單（v2 新增，robust_bias.py 穩健度 10/10 通過；LB_RETEST=0 可關閉）：
  • 紐約 08:00（台灣冬令 21:00）第一筆「已經分批出過一半」或「還在場內而且賺錢」→ 方向成立
  • 價格還在突破價外面 → 在突破價掛限價單等回測，停損跟第一筆一樣，停利一樣是 2.5R 出一半＋保本
  • 第一筆還在場內時等於加碼；第一筆已出場時是新倉
  • 12:00 前沒成交就取消；14:00 一樣全部平倉

安全設計：
  • 只連 BingX 模擬倉網域（open-api-vst），寫死在程式裡，改環境變數也切不到真倉
  • 金鑰只從環境變數讀（沿用你原本的 BINGX_API_KEY / BINGX_API_SECRET）
  • 進場用「市價單＋附帶停損」，成交當下就有保護；保護單掛不上就立刻平倉
  • 重新部署或重啟後，會依交易所上的實際持倉接續，不會重複進場
  • 出場方式（LB_EXIT／LB_PART_R／LB_RR）改了，累計筆數自動從 0 重新算

用法（加進原本的機器人）：
    import london_bot
    london_bot.start_in_background()
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import logging
import math
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger("london_bot")

# 匯入失敗時不讓主程式當掉，只是這個模組不啟動
try:
    import requests
except ImportError:                       # pragma: no cover
    requests = None

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
    TPE = ZoneInfo("Asia/Taipei")
except Exception:                         # pragma: no cover（缺 tzdata 時）
    NY = TPE = None

UTC = timezone.utc

# ── 連線目的地（寫死）──────────────────────────────────────────────
VST_BASES = ("https://open-api-vst.bingx.com", "https://open-api-vst.bingx.pro")   # 模擬倉
PROD_PUBLIC = "https://open-api.bingx.com"   # 只在模擬倉抓不到行情時，拿來讀「公開」K 線與價格，不帶金鑰

TAG = "🥇［倫敦突破・模擬倉］"
MIN = 60_000
RT_KIND = "回測單"
PROTECT_TYPES = ("STOP_MARKET", "TAKE_PROFIT_MARKET")
HOUR = 60 * MIN
TIME_RESYNC_SEC = 600          # 每 10 分鐘重新跟 BingX 對時一次

# 進場前波動（regime_test.py／target_test.py，2018～2026 Dukascopy）：H1 的 ATR(14) ÷ 最近 240 根 H1 ATR 的平均
# 門檻＝2018～2022 年 H1 的三分位；期望值、勝率＝那一區的歷史平均（R 已扣點差 0.30）。只用來顯示，不影響下單。
VOL_LO, VOL_HI = 0.8884, 1.0497
VOL_EV = {"首筆": {"低": (-0.04, 0.40), "中": (0.19, 0.50), "高": (0.10, 0.45)},
          RT_KIND: {"低": (0.07, 0.48), "中": (0.16, 0.53), "高": (0.12, 0.55)}}


def gold_closed(ms: int) -> bool:
    """跟回測一樣：紐約週五 17:00～週日 18:00 不算（BingX 黃金 24 小時都有成交，回測用的現貨資料沒有）。"""
    t = datetime.fromtimestamp(ms / 1000, NY or UTC)
    d, h = t.weekday(), t.hour
    return d == 5 or (d == 4 and h >= 17) or (d == 6 and h < 18)


def vol_ratio(bars: list, n: int = 14, avg: int = 240) -> float | None:
    """H1 的 ATR(n)（Wilder）÷ 最近 avg 根 ATR 的平均，跟 regime_test 同算法。bars：已收盤、由舊到新。"""
    if len(bars) < avg + n + 100:
        return None
    tr = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i][2], bars[i][3], bars[i - 1][4]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = [sum(tr[:n]) / n]
    for x in tr[n:]:
        atr.append(atr[-1] + (x - atr[-1]) / n)
    m = sum(atr[-avg:]) / avg
    return atr[-1] / m if m > 0 else None


def _is_tp(order_type: str) -> bool:
    return "TAKE_PROFIT" in order_type


def _is_sl(order_type: str) -> bool:
    return "STOP" in order_type and "TAKE_PROFIT" not in order_type and "TRAILING" not in order_type


def _norm_status(s) -> str:
    """BingX 不同端點的狀態拼法不一樣（PARTIALLY_FILLED／PARTIALLYFILLED、CANCELED／CANCELLED），統一。"""
    return str(s or "").upper().replace("_", "").replace("CANCELED", "CANCELLED")


# ════════════════════════════ 設定 ════════════════════════════
def _env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.environ.get(n)
        if v is not None and v.strip() != "":
            return v.strip()
    return default


def _from_config_module(attr: str) -> str:
    """環境變數沒有時，退而讀你原本機器人的 config.py。"""
    try:
        import config                     # noqa: PLC0415
        v = getattr(config, attr, "")
        return str(v).strip() if v else ""
    except Exception:                     # noqa: BLE001
        return ""


@dataclass
class Cfg:
    api_key: str = ""
    secret: str = ""
    tg_token: str = ""
    tg_chat: str = ""
    symbol: str = ""                 # 空白 = 自動找 BingX 黃金合約
    # 策略（與回測相同，刻意不開放用環境變數改，避免改到沒驗證過的參數）
    range_start: str = "20:00"
    range_end: str = "01:00"
    trade_end: str = "14:00"
    min_pct: float = 0.30
    max_pct: float = 1.60
    sl_cap_pct: float = 0.60
    buf_pct: float = 0.02
    max_lev: float = 20.0
    # 可調
    risk_pct: float = 0.5
    rr: float = 1.0
    leverage: int = 5
    max_trades: int = 100
    poll_sec: float = 2.0
    data_dir: str = "lb_data"
    retest: bool = True              # 回測單
    rt_start: str = "08:00"          # 紐約時間：判斷方向、掛單
    rt_cancel: str = "12:00"         # 紐約時間：沒成交就取消
    exit_mode: str = "split"         # split：2.5R 先出一半＋剩下保本跑到 14:00（v3）｜fixed：固定停利 rr（v2）
    part_r: float = 2.5              # 分批停利的位置（R）
    part_frac: float = 0.5           # 分批出場的比例

    @classmethod
    def from_env(cls) -> "Cfg":
        c = cls()
        c.api_key = _env("LB_API_KEY", "BINGX_API_KEY") or _from_config_module("BINGX_API_KEY")
        c.secret = (_env("LB_API_SECRET", "BINGX_API_SECRET", "BINGX_SECRET_KEY")
                    or _from_config_module("BINGX_API_SECRET"))
        c.tg_token = _env("LB_TG_TOKEN", "TELEGRAM_BOT_TOKEN") or _from_config_module("TELEGRAM_BOT_TOKEN")
        c.tg_chat = _env("LB_TG_CHAT_ID", "TELEGRAM_CHAT_ID") or _from_config_module("TELEGRAM_CHAT_ID")
        c.symbol = _env("LB_SYMBOL").upper()
        c.risk_pct = float(_env("LB_RISK_PCT", default="0.5"))
        c.rr = float(_env("LB_RR", default="1.0"))
        c.leverage = int(float(_env("LB_LEVERAGE", default="5")))
        c.max_trades = int(float(_env("LB_MAX_TRADES", default="100")))
        c.poll_sec = float(_env("LB_POLL_SEC", default="2"))
        c.data_dir = _env("LB_DATA_DIR", default="lb_data")
        c.retest = _env("LB_RETEST", default="1").lower() not in ("0", "false", "no", "off")
        c.exit_mode = _env("LB_EXIT", default="split").lower()
        c.part_r = float(_env("LB_PART_R", default="2.5"))
        c.validate()
        return c

    def validate(self):
        if not self.api_key or not self.secret:
            raise ValueError("找不到 BingX 金鑰（BINGX_API_KEY / BINGX_API_SECRET）")
        if not 0 < self.risk_pct <= 2:
            raise ValueError("LB_RISK_PCT 要在 0～2 之間")
        if not 0.5 <= self.rr <= 3:
            raise ValueError("LB_RR 要在 0.5～3 之間")
        if not 1 <= self.leverage <= 20:
            raise ValueError("LB_LEVERAGE 要在 1～20 之間")
        if self.max_trades < 1:
            raise ValueError("LB_MAX_TRADES 至少 1")
        if self.exit_mode not in ("split", "fixed"):
            raise ValueError("LB_EXIT 只能是 split 或 fixed")
        if not 1.5 <= self.part_r <= 4:
            raise ValueError("LB_PART_R 要在 1.5～4 之間（回測驗證過 2～3）")
        if not 0.2 <= self.part_frac <= 0.8:
            raise ValueError("分批比例要在 0.2～0.8 之間")
        self.poll_sec = max(1.0, self.poll_sec)      # 行情 API 每個 IP 每秒 1 次，不能更快


# ════════════════════════════ 小工具 ════════════════════════════
def _f(x, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def ny_dt(d: date, hhmm: str) -> datetime:
    h, m = (int(v) for v in hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY)


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def ms_to_tpe(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).astimezone(TPE).strftime("%m/%d %H:%M")


def _dur(ms: int) -> str:
    m = max(0, int(ms // MIN))
    return f"{m // 60} 小時 {m % 60} 分" if m >= 60 else f"{m} 分"


@dataclass
class Spec:
    symbol: str
    price_prec: int
    qty_prec: int
    min_qty: float
    min_usdt: float


@dataclass
class PosInfo:
    side: int          # 1 多、-1 空
    qty: float
    avg: float


@dataclass
class OrderInfo:
    order_id: str
    type: str
    side: str
    status: str
    stop: float
    avg: float
    time_ms: int
    qty: float = 0.0          # 已成交數量
    price: float = 0.0        # 限價單價格


# ════════════════════════════ BingX 連線 ════════════════════════════
class BingXError(Exception):
    """交易所有回應、但回傳錯誤碼（code ≠ 0）。"""

    def __init__(self, code, msg, path):
        super().__init__(f"{code} {msg}（{path}）")
        self.code, self.msg, self.path = code, msg, path


class OutcomeUnknown(Exception):
    """下單類請求沒收到確定回應：不能假設成功或失敗，要先查狀態。"""


def _ser(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


class BingX:
    def __init__(self, api_key: str, secret: str):
        if not api_key or not secret:
            raise ValueError("缺少 BingX 金鑰")
        self._key = api_key
        self._secret = secret.encode()
        self.http = requests.Session()
        self.offset = 0                 # 伺服器時間 − 本機時間（毫秒）
        self._synced_at = 0.0           # 上次對時的本機時間（秒）
        self.spec: Spec | None = None
        self.dual: bool | None = None   # True 雙向持倉、False 單向
        self.price_source = ""

    # ── 公開行情（不簽名、不帶金鑰）──
    def _public(self, paths, params=None, allow_prod=True):
        bases = list(VST_BASES) + ([PROD_PUBLIC] if allow_prod else [])
        paths = [paths] if isinstance(paths, str) else list(paths)
        last: Exception | None = None
        for base in bases:
            for path in paths:
                try:
                    r = self.http.get(base + path, params=params or {}, timeout=10, allow_redirects=False)
                    if r.status_code != 200:
                        last = RuntimeError(f"HTTP {r.status_code}（{path}）")
                        continue
                    j = r.json()
                except (requests.RequestException, ValueError) as e:
                    last = RuntimeError(f"{type(e).__name__}（{path}）")
                    continue
                if str(j.get("code", 0)) != "0":
                    last = BingXError(j.get("code"), j.get("msg", ""), path)
                    continue
                self.price_source = "模擬倉" if base in VST_BASES else "正式站公開行情"
                return j.get("data")
        raise last or RuntimeError("行情請求失敗")

    # ── 簽名請求（只會打到模擬倉）──
    def _signed(self, method: str, path: str, params: dict | None = None):
        if time.time() - self._synced_at > TIME_RESYNC_SEC:
            self._try_sync()                    # 定期重新對時，避免主機時鐘慢慢飄掉
        try:
            return self._signed_once(method, path, params)
        except BingXError as e:
            if str(e.code) != "109400":
                raise
            # 109400 = 時間戳超出 recvWindow：交易所直接拒絕、沒有執行，重新對時後再送一次是安全的
            log.warning("BingX 時間戳誤差過大，重新對時後重送：%s", e.msg)
            self.sync_time()
            return self._signed_once(method, path, params)

    def _try_sync(self):
        try:
            self.sync_time()
        except Exception as e:                  # noqa: BLE001 對時失敗不影響這次請求，下次再試
            self._synced_at = time.time() - TIME_RESYNC_SEC + 60
            log.warning("重新對時失敗：%s", e)

    def _signed_once(self, method: str, path: str, params: dict | None = None):
        p = {k: v for k, v in (params or {}).items() if v is not None}
        p["timestamp"] = int(time.time() * 1000) + self.offset
        p["recvWindow"] = 5000
        items = sorted((k, _ser(v)) for k, v in p.items())
        for k, v in items:
            if any(ch in v for ch in "&=?#\r\n"):
                raise ValueError(f"參數 {k} 含有不允許的字元")
        canonical = "&".join(f"{k}={v}" for k, v in items)
        sig = hmac.new(self._secret, canonical.encode(), hashlib.sha256).hexdigest()
        if "[" in canonical or "{" in canonical:      # JSON 參數：網址裡只編碼值，簽名用原字串
            query = "&".join(f"{k}={urllib.parse.quote(v, safe='') if ('[' in v or '{' in v) else v}"
                             for k, v in items)
        else:
            query = canonical
        query += f"&signature={sig}"
        bases = VST_BASES if method == "GET" else VST_BASES[:1]     # 寫入只送一次，不換網域重送
        for i, base in enumerate(bases):
            if base not in VST_BASES:                                # 硬性限制：只連模擬倉
                raise RuntimeError("拒絕連線到非模擬倉網域")
            try:
                r = self.http.request(method, f"{base}{path}?{query}",
                                      headers={"X-BX-APIKEY": self._key},
                                      timeout=10, allow_redirects=False)
            except requests.RequestException as e:
                if method != "GET":
                    raise OutcomeUnknown(f"{path}：{type(e).__name__}") from None
                if i == len(bases) - 1:
                    raise RuntimeError(f"{path}：{type(e).__name__}") from None
                continue
            if r.status_code != 200:
                if method != "GET":
                    raise OutcomeUnknown(f"{path}：HTTP {r.status_code}")
                raise RuntimeError(f"{path}：HTTP {r.status_code}")
            try:
                j = r.json()
            except ValueError:
                if method != "GET":
                    raise OutcomeUnknown(f"{path}：回應不是 JSON") from None
                raise RuntimeError(f"{path}：回應不是 JSON") from None
            if str(j.get("code", 0)) != "0":
                raise BingXError(j.get("code"), j.get("msg", ""), path)
            return j.get("data")
        raise RuntimeError(f"{path}：請求失敗")

    # ── 初始化 ──
    def sync_time(self):
        t0 = time.time()
        d = self._public("/openApi/swap/v2/server/time", allow_prod=False)
        t1 = time.time()
        self.offset = int(d["serverTime"]) - int((t0 + t1) / 2 * 1000)
        self._synced_at = time.time()

    def resolve_contract(self, hint: str = "") -> Spec:
        data = self._public("/openApi/swap/v2/quote/contracts", allow_prod=False) or []
        rows = data if isinstance(data, list) else data.get("contracts", [])
        by = {str(r.get("symbol", "")).upper(): r for r in rows}
        if hint:
            r = by.get(hint.upper())
            if r is None:
                raise RuntimeError(f"模擬倉找不到合約 {hint}")
        else:
            r = by.get("NCCOGOLD2USD-USDT")
            if r is None:
                golds = [s for s in by if "GOLD" in s and s.startswith("NC")]
                if len(golds) != 1:
                    cands = [s for s in by if "GOLD" in s or "XAU" in s]
                    raise RuntimeError(f"找不到唯一的黃金合約，請設定 LB_SYMBOL。候選：{cands}")
                r = by[golds[0]]
        self.spec = Spec(str(r["symbol"]).upper(), int(r.get("pricePrecision", 2)),
                         int(r.get("quantityPrecision", 2)), _f(r.get("tradeMinQuantity")),
                         _f(r.get("tradeMinUSDT")))
        return self.spec

    def dual_mode(self) -> bool:
        d = self._signed("GET", "/openApi/swap/v1/positionSide/dual")
        v = d.get("dualSidePosition") if isinstance(d, dict) else d
        self.dual = str(v).strip().lower() == "true"
        return self.dual

    def set_leverage(self, lev: int):
        for side in (("LONG", "SHORT") if self.dual else ("BOTH",)):
            self._signed("POST", "/openApi/swap/v2/trade/leverage",
                         {"symbol": self.spec.symbol, "side": side, "leverage": int(lev)})

    # ── 查詢 ──
    def equity(self) -> float:
        try:
            d = self._signed("GET", "/openApi/swap/v3/user/balance")
            rows = d if isinstance(d, list) else [d]
        except BingXError:
            d = self._signed("GET", "/openApi/swap/v2/user/balance")
            rows = [d.get("balance", d)] if isinstance(d, dict) else list(d or [])
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            raise RuntimeError("查不到模擬倉餘額")
        pick = None
        for asset in ("VST", "USDT"):
            pick = next((r for r in rows if str(r.get("asset", "")).upper() == asset), None)
            if pick:
                break
        pick = pick or max(rows, key=lambda r: _f(r.get("equity")))
        return _f(pick.get("equity")) or _f(pick.get("balance"))

    def klines(self, start_ms: int, end_ms: int, interval: str = "1m") -> list[tuple]:
        """回傳開盤時間在 [start_ms, end_ms) 的 K 線（預設 1 分 K）：(time, open, high, low, close)，由舊到新。"""
        d = self._public("/openApi/swap/v3/quote/klines",
                         {"symbol": self.spec.symbol, "interval": interval,
                          "startTime": int(start_ms), "endTime": int(end_ms) - 1, "limit": 1440})
        out = {}
        for r in d or []:
            if isinstance(r, dict):
                row = (int(r["time"]), _f(r["open"]), _f(r["high"]), _f(r["low"]), _f(r["close"]))
            else:
                row = (int(r[0]), _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]))
            if start_ms <= row[0] < end_ms and row[2] > 0:
                out[row[0]] = row
        return [out[k] for k in sorted(out)]

    def price(self) -> float:
        d = self._public(["/openApi/swap/v1/ticker/price", "/openApi/swap/v2/quote/price"],
                         {"symbol": self.spec.symbol})
        rows = d if isinstance(d, list) else [d]
        for r in rows:
            if isinstance(r, dict) and str(r.get("symbol", "")).upper() == self.spec.symbol:
                px = _f(r.get("price"))
                if px > 0:
                    return px
        if len(rows) == 1 and isinstance(rows[0], dict) and _f(rows[0].get("price")) > 0:
            return _f(rows[0]["price"])
        raise RuntimeError("價格回應格式不對")

    def positions(self) -> list[PosInfo]:
        d = self._signed("GET", "/openApi/swap/v2/user/positions", {"symbol": self.spec.symbol})
        rows = d if isinstance(d, list) else (d or {}).get("positions", []) if isinstance(d, dict) else []
        out = []
        for r in rows:
            if str(r.get("symbol", "")).upper() != self.spec.symbol:
                continue
            amt = _f(r.get("positionAmt"))
            if abs(amt) <= 0:
                continue
            ps = str(r.get("positionSide", "")).upper()
            side = 1 if ps == "LONG" else -1 if ps == "SHORT" else (1 if amt > 0 else -1)
            out.append(PosInfo(side, abs(amt), _f(r.get("avgPrice"))))
        return out

    @staticmethod
    def _order(r: dict) -> OrderInfo:
        return OrderInfo(str(r.get("orderId", r.get("orderID", ""))), str(r.get("type", "")).upper(),
                         str(r.get("side", "")).upper(), str(r.get("status", "")).upper(),
                         _f(r.get("stopPrice")), _f(r.get("avgPrice")),
                         int(_f(r.get("updateTime")) or _f(r.get("time"))),
                         _f(r.get("executedQty")), _f(r.get("price")))

    def open_orders(self) -> list[OrderInfo]:
        d = self._signed("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": self.spec.symbol})
        rows = d.get("orders", []) if isinstance(d, dict) else (d or [])
        return [self._order(r) for r in rows if isinstance(r, dict)]

    def all_orders(self, start_ms: int, end_ms: int) -> list[OrderInfo]:
        start_ms = max(int(start_ms), int(end_ms) - 7 * 86_400_000 + 1000)   # 交易所限制最多 7 天
        d = self._signed("GET", "/openApi/swap/v2/trade/allOrders",
                         {"symbol": self.spec.symbol, "startTime": start_ms, "endTime": int(end_ms),
                          "limit": 100})
        rows = d.get("orders", []) if isinstance(d, dict) else (d or [])
        return [self._order(r) for r in rows if isinstance(r, dict)]

    # ── 下單 ──
    def _fp(self, x: float) -> str:
        return f"{round(x, self.spec.price_prec):.{self.spec.price_prec}f}"

    def _fq(self, q: float) -> str:
        return f"{q:.{self.spec.qty_prec}f}"

    def _pos_side(self, side: int) -> str:
        return ("LONG" if side == 1 else "SHORT") if self.dual else "BOTH"

    def _attach(self, sl: float | None, tp: float | None) -> dict:
        pp = self.spec.price_prec
        out = {}
        if sl is not None:
            out["stopLoss"] = json.dumps({"type": "STOP_MARKET", "stopPrice": round(sl, pp),
                                          "workingType": "CONTRACT_PRICE"}, separators=(",", ":"))
        if tp is not None:
            out["takeProfit"] = json.dumps({"type": "TAKE_PROFIT_MARKET", "stopPrice": round(tp, pp),
                                            "workingType": "CONTRACT_PRICE"}, separators=(",", ":"))
        return out

    def open_market(self, side: int, qty: float, sl: float | None, tp: float | None) -> str:
        p = {"symbol": self.spec.symbol, "type": "MARKET", "side": "BUY" if side == 1 else "SELL",
             "positionSide": self._pos_side(side), "quantity": self._fq(qty)}
        if sl is not None:                                    # v2：停損＋停利一起附帶；v3：只附帶停損
            p.update(self._attach(sl, tp))
        d = self._signed("POST", "/openApi/swap/v2/trade/order", p)
        o = d.get("order", d) if isinstance(d, dict) else {}
        return str(o.get("orderId", o.get("orderID", "")))

    def open_limit(self, side: int, qty: float, price: float, sl: float | None, tp: float | None) -> str:
        p = {"symbol": self.spec.symbol, "type": "LIMIT", "side": "BUY" if side == 1 else "SELL",
             "positionSide": self._pos_side(side), "quantity": self._fq(qty), "price": self._fp(price),
             "timeInForce": "GTC"}
        if sl is not None:
            p.update(self._attach(sl, tp))
        d = self._signed("POST", "/openApi/swap/v2/trade/order", p)
        o = d.get("order", d) if isinstance(d, dict) else {}
        return str(o.get("orderId", o.get("orderID", "")))

    def query_order(self, order_id: str) -> OrderInfo:
        d = self._signed("GET", "/openApi/swap/v2/trade/order", {"symbol": self.spec.symbol, "orderId": order_id})
        o = d.get("order", d) if isinstance(d, dict) else {}
        return self._order(o if isinstance(o, dict) else {})

    def cancel_order(self, order_id: str):
        self._signed("DELETE", "/openApi/swap/v2/trade/order", {"symbol": self.spec.symbol, "orderId": order_id})

    def place_protect(self, side: int, qty: float, kind: str, price: float):
        """持倉的獨立停損（kind="sl"）或停利（kind="tp"），觸發時整筆平倉。"""
        self._signed("POST", "/openApi/swap/v2/trade/order", {
            "symbol": self.spec.symbol, "type": "STOP_MARKET" if kind == "sl" else "TAKE_PROFIT_MARKET",
            "side": "SELL" if side == 1 else "BUY", "positionSide": self._pos_side(side),
            "quantity": self._fq(qty), "stopPrice": self._fp(price),
            "workingType": "CONTRACT_PRICE", "closePosition": "true"})

    def place_reduce(self, side: int, qty: float, kind: str, price: float) -> str:
        """只平掉指定數量的停損（kind="sl"）或停利（kind="tp"）單（分批用），回傳訂單編號。"""
        p = {"symbol": self.spec.symbol, "type": "STOP_MARKET" if kind == "sl" else "TAKE_PROFIT_MARKET",
             "side": "SELL" if side == 1 else "BUY", "positionSide": self._pos_side(side),
             "quantity": self._fq(qty), "stopPrice": self._fp(price), "workingType": "CONTRACT_PRICE"}
        if not self.dual:
            p["reduceOnly"] = "true"
        d = self._signed("POST", "/openApi/swap/v2/trade/order", p)
        o = d.get("order", d) if isinstance(d, dict) else {}
        return str(o.get("orderId", o.get("orderID", "")))

    def close_all(self):
        self._signed("POST", "/openApi/swap/v2/trade/closeAllPositions", {"symbol": self.spec.symbol})

    def close_market(self, side: int, qty: float):
        p = {"symbol": self.spec.symbol, "type": "MARKET", "side": "SELL" if side == 1 else "BUY",
             "positionSide": self._pos_side(side), "quantity": self._fq(qty)}
        if not self.dual:
            p["reduceOnly"] = "true"
        self._signed("POST", "/openApi/swap/v2/trade/order", p)

    def cancel_all(self, types: tuple[str, ...] | None = None):
        """取消掛單；types 給了就只取消這些類型（伺服器端取消，連 openOrders 看不到的附帶單也會清掉）。"""
        if not types:
            self._signed("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": self.spec.symbol})
            return
        last = None
        for t in types:
            try:
                self._signed("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": self.spec.symbol, "type": t})
            except BingXError as e:                           # 沒有這類掛單時可能回錯誤，繼續下一種
                last = e
        if last is not None:
            log.info("部分類型取消時回錯誤（多半是沒有該類掛單）：%s", last)


# ════════════════════════════ Telegram ════════════════════════════
class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token, self.chat = token, str(chat_id or "")
        self.http = requests.Session() if requests else None

    def send(self, text: str):
        if not self.token or not self.chat or self.http is None:
            log.info("[未設定 Telegram] %s", text)
            return
        try:
            r = self.http.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                               json={"chat_id": self.chat, "text": text[:4000],
                                     "disable_web_page_preview": True}, timeout=10)
            if r.status_code != 200:
                log.warning("Telegram 回應 %s", r.status_code)
        except Exception as e:            # noqa: BLE001  只記錯誤類型，避免把 token 寫進日誌
            log.warning("Telegram 傳送失敗：%s", type(e).__name__)


# ════════════════════════════ 策略主體 ════════════════════════════
class LondonBot:
    def __init__(self, cfg: Cfg, ex, notifier, sleep=time.sleep, startup_delay: float = 60):
        self.cfg, self.ex, self.tg = cfg, ex, notifier
        self.sleep = sleep
        self.startup_delay = startup_delay
        self.ready = False
        self.spec: Spec | None = None
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.state_path = os.path.join(cfg.data_dir, "lb_state.json")
        self.csv_path = os.path.join(cfg.data_dir, "lb_trades.csv")
        self.st = self._load()
        self._h1 = None                                   # (小時, H1 K 線)：算波動用的快取
        self.now = datetime.now(UTC)
        self._err_seen: dict[str, float] = {}
        self._next_kline_ms = 0
        self._next_pos_ms = 0
        self._next_sanity_ms = 0
        self._retry_ms = 0                 # 平倉失敗後，下次重試的時間

    # ── 狀態存檔 ──
    @staticmethod
    def _default_state() -> dict:
        return {"day": None, "phase": "idle", "plan": None, "pos": None, "last_check_ms": None,
                "stopped": False, "n": 0, "wins": 0, "sum_r": 0.0, "sum_slip": 0.0,
                "first": None, "rt": None, "rt_checked": None, "n_rt": 0, "wins_rt": 0, "sum_r_rt": 0.0, "vb": {}}

    def _load(self) -> dict:
        st = self._default_state()
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                st.update(json.load(fh))
        except FileNotFoundError:
            pass
        except Exception as e:            # noqa: BLE001
            log.warning("狀態檔讀取失敗，從頭開始：%s", e)
        return st

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.st, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_path)

    def _notify(self, text: str):
        log.info(text.replace("\n", " | "))
        self.tg.send(f"{TAG}\n{text}")

    def _error(self, msg: str):
        log.error(msg)
        now = time.time()
        if now - self._err_seen.get(msg, 0) > 1800:           # 同一個錯誤 30 分鐘內只通知一次
            self._err_seen[msg] = now
            self.tg.send(f"{TAG}\n⚠️ {msg}")

    def _now_ms(self) -> int:
        return to_ms(self.now)

    # ── 主迴圈 ──
    def run_forever(self, stop: threading.Event | None = None):
        stop = stop or threading.Event()
        if self.startup_delay:
            log.info("倫敦突破模組 %s 秒後開始（避開重新部署時新舊程式重疊）", self.startup_delay)
            self.sleep(self.startup_delay)
        while not stop.is_set():
            extra = 0.0
            try:
                self.tick(datetime.now(UTC))
            except BingXError as e:
                self._error(f"BingX 錯誤 {e.code}：{e.msg}（{e.path}）")
                extra = 15.0 if str(e.code) == "100410" else 5.0     # 100410 = 太頻繁
            except OutcomeUnknown as e:
                self._error(f"下單結果不明：{e}，下一輪會先查持倉再決定")
                extra = 3.0
            except Exception as e:        # noqa: BLE001
                log.exception("倫敦突破模組錯誤")
                self._error(f"程式錯誤 {type(e).__name__}：{e}")
                extra = 10.0
            self.sleep(self.cfg.poll_sec + extra)

    def setup(self):
        self.ex.sync_time()
        self.spec = self.ex.resolve_contract(self.cfg.symbol)
        self.ex.dual_mode()
        try:
            self.ex.set_leverage(self.cfg.leverage)
        except BingXError as e:
            self._error(f"設定槓桿失敗（{e.code} {e.msg}），沿用帳戶目前的槓桿")
        st = self.st
        mode = f"split{self.cfg.part_r:g}" if self.split else f"fixed{self.cfg.rr:g}"
        reset_note = ""
        if st.get("exit_mode", "fixed1" if st["n"] else None) not in (mode, None):
            old_n = st["n"]                                   # 出場方式換了：統計從 0 重新算（舊交易留在舊的 CSV）
            st.update(n=0, wins=0, sum_r=0.0, sum_slip=0.0, n_rt=0, wins_rt=0, sum_r_rt=0.0, stopped=False, vb={})
            reset_note = f"\n🆕 出場方式改了，累計筆數從 0 重新算（之前的 {old_n} 筆會另存成 lb_trades_old_….csv）"
        st["exit_mode"] = mode
        self._save()
        self._reconcile()
        eq = self.ex.equity()
        self.ready = True
        self._notify(
            f"✅ 已啟動\n合約：{self.spec.symbol}（模擬倉）\n權益：{eq:,.2f}\n"
            f"每筆風險 {self.cfg.risk_pct}%｜{self._exit_desc()}｜槓桿 {self.cfg.leverage}x｜"
            f"{'雙向' if self.ex.dual else '單向'}持倉\n"
            f"回測單：{'開（紐約 08:00 方向成立就掛）' if self.cfg.retest else '關'}\n"
            f"已完成 {st['n']}/{self.cfg.max_trades} 筆"
            + ("（已達上限，不再下新單）" if st["stopped"] else "") + reset_note)

    @property
    def split(self) -> bool:
        return self.cfg.exit_mode == "split"

    def _exit_desc(self) -> str:
        if self.split:
            return f"停利：{self.cfg.part_r:g}R 出一半＋剩下保本跑到 14:00"
        return f"停利 {self.cfg.rr}R"

    def tick(self, now: datetime):
        self.now = now
        if not self.ready:
            self.setup()
        st = self.st
        if st["phase"] == "watching":
            self._tick_watch()
        elif st["phase"] == "in_pos":
            self._tick_pos()
        elif st["phase"] == "rt_wait":
            self._tick_rt_wait()
        elif st["phase"] == "entering":
            # 進場流程中斷（例如查持倉時斷線）：等 15 秒讓持倉出現，再依交易所實況接續
            if self._now_ms() - (st["pos"] or {}).get("entry_ms", 0) > 15_000:
                self._reconcile()
        if self.cfg.retest and st["phase"] in ("watching", "in_pos", "done"):
            self._maybe_retest()
        if st["phase"] in ("idle", "done"):
            self._sanity()
            if not st["stopped"]:
                self._maybe_new_day()

    # ── 每天開盤前：算區間、掛計畫 ──
    def _maybe_new_day(self):
        ny = self.now.astimezone(NY)
        d = ny.date()
        if self.st["day"] == d.isoformat() or d.weekday() >= 5:
            return
        if ny < ny_dt(d, self.cfg.range_end) + timedelta(seconds=20):
            return
        self._start_day(d)

    def _start_day(self, d: date):
        st = self.st
        st.update(day=d.isoformat(), phase="done", plan=None, pos=None, last_check_ms=None,
                  first=None, rt=None, rt_checked=None)
        if self.now.astimezone(NY) >= ny_dt(d, self.cfg.trade_end):
            self._save()                                      # 開機時已過 14:00，今天直接略過
            return
        try:
            if not self.ex.positions():
                self.ex.cancel_all()                          # 每天開始前清掉所有殘留掛單（包括查不到的附帶單）
        except (BingXError, OutcomeUnknown) as e:
            log.warning("開盤前清掛單失敗：%s", e)
        plan, why = self._compute_plan(d)
        if plan is None:
            self._save()
            self._notify(f"⏸️ {d.month}/{d.day} 不交易：{why}")
            return
        st.update(plan=plan, phase="watching", last_check_ms=plan["range_end_ms"])
        self._save()
        self._next_kline_ms = 0                               # 立刻補查開機前有沒有觸價
        self._notify(self._plan_text(plan) + self._vol_text("首筆", self._vol(self._now_ms()), preview=True))

    def _compute_plan(self, d: date):
        c = self.cfg
        s_ms = to_ms(ny_dt(d - timedelta(days=1), c.range_start))
        e_ms = to_ms(ny_dt(d, c.range_end))
        bars = self.ex.klines(s_ms, e_ms)
        need = (e_ms - s_ms) // MIN
        if len(bars) < 0.8 * need:
            return None, f"K 線不足（{len(bars)}/{need} 根，可能休市）"
        hi = max(b[2] for b in bars)
        lo = min(b[3] for b in bars)
        ref = bars[-1][4]
        rng = (hi - lo) / ref * 100
        if not c.min_pct <= rng <= c.max_pct:
            return None, f"區間高度 {rng:.2f}%（要在 {c.min_pct}%～{c.max_pct}% 之間）"
        equity = self.ex.equity()
        pp = self.spec.price_prec
        buf, cap = ref * c.buf_pct / 100, ref * c.sl_cap_pct / 100
        k = c.part_r if self.split else c.rr                  # 分批：tp 是第一批（2.5R）的預估價，實際以成交價重算
        le = hi + buf
        ls = max(lo - buf, le - cap)
        lt = le + k * (le - ls)
        se = lo - buf
        ss = min(hi + buf, se + cap)
        stp = se - k * (ss - se)
        sides = {}
        for key, e, s, t in (("long", le, ls, lt), ("short", se, ss, stp)):
            e, s, t = round(e, pp), round(s, pp), round(t, pp)
            q = self._qty(equity, e, s)
            if q <= 0:
                return None, "算出來的數量低於交易所最小下單量"
            sides[key] = {"entry": e, "sl": s, "tp": t, "qty": q}
        return {"day": d.isoformat(), "hi": hi, "lo": lo, "ref": ref, "rng": rng, "equity": equity,
                "range_end_ms": e_ms, "end_ms": to_ms(ny_dt(d, c.trade_end)), **sides}, ""

    def _qty(self, equity: float, entry: float, sl: float) -> float:
        d = abs(entry - sl)
        if d <= 0 or entry <= 0:
            return 0.0
        lev = min(self.cfg.max_lev, self.cfg.leverage * 0.9)          # 留 10% 保證金緩衝
        q = min(equity * self.cfg.risk_pct / 100 / d, equity * lev / entry)
        qp = self.spec.qty_prec
        q = math.floor(q * 10 ** qp + 1e-9) / 10 ** qp
        if q <= 0 or q < self.spec.min_qty or q * entry < self.spec.min_usdt:
            return 0.0
        return round(q, qp)

    def _vol(self, t_ms: int):
        """t_ms 之前最後一根已收盤 H1 的「波動擴張」→ (值, 低／中／高)；抓不到回傳 None。只用來顯示。"""
        try:
            key = int(t_ms) // HOUR
            if self._h1 is None or self._h1[0] != key:
                self._h1 = (key, self.ex.klines(int(t_ms) - 55 * 24 * HOUR, int(t_ms), "1h"))
            bars = [b for b in self._h1[1] if b[0] + HOUR <= t_ms and not gold_closed(b[0])]
            v = vol_ratio(bars)
        except Exception as e:            # noqa: BLE001
            log.warning("算波動失敗：%s", e)
            return None
        if v is None:
            return None
        return round(v, 3), ("高" if v >= VOL_HI else "低" if v <= VOL_LO else "中")

    @staticmethod
    def _vol_text(kind: str, v, preview: bool = False) -> str:
        if not v:
            return "\n📊 波動：H1 資料不足，這筆沒有期望值"
        ev, win = VOL_EV.get(kind, VOL_EV["首筆"])[v[1]]
        if preview:
            return (f"\n📊 目前波動 {v[1]}（{v[0]:.2f}）→ 現在突破的話，首筆回測期望值 {ev:+.2f}R、勝率 {win:.0%}"
                    f"（觸發時會再算一次）")
        return f"\n📊 進場前波動 {v[1]}（{v[0]:.2f}）→ 這類{kind}回測期望值 {ev:+.2f}R、勝率 {win:.0%}（只顯示，照常下單）"

    def _vb_text(self) -> str:
        vb = self.st.get("vb") or {}
        parts = [f"{k} {vb[k][0]} 筆 {vb[k][1] / vb[k][0]:+.2f}R" for k in ("低", "中", "高") if vb.get(k) and vb[k][0]]
        return ("\n   依進場前波動：" + "｜".join(parts)) if parts else ""

    def _plan_text(self, p: dict) -> str:
        d = date.fromisoformat(p["day"])
        L, S = p["long"], p["short"]
        tpn = f"{self.cfg.part_r:g}R 出一半" if self.split else "停利"
        return (f"📐 {d.month}/{d.day} 區間（紐約 20:00～01:00）\n"
                f"高 {p['hi']:,.2f}｜低 {p['lo']:,.2f}｜高度 {p['rng']:.2f}%\n"
                f"做多：突破 {L['entry']:,.2f} → 停損 {L['sl']:,.2f}｜{tpn} {L['tp']:,.2f}｜數量 {L['qty']}\n"
                f"做空：跌破 {S['entry']:,.2f} → 停損 {S['sl']:,.2f}｜{tpn} {S['tp']:,.2f}｜數量 {S['qty']}\n"
                + ("剩下一半：停損移到進場價，紐約 14:00 平倉\n" if self.split else "")
                + f"每筆風險約 {p['equity'] * self.cfg.risk_pct / 100:,.0f}｜"
                f"有效到台灣 {ms_to_tpe(p['end_ms'])}"
                + (f"\n方向成立的話，台灣 {ms_to_tpe(to_ms(ny_dt(d, self.cfg.rt_start)))[-5:]} 會掛回測單"
                   if self.cfg.retest else ""))

    # ── 等待觸價 ──
    def _tick_watch(self):
        st, plan = self.st, self.st["plan"]
        if not plan:                                          # 狀態檔不完整：今天直接收工
            st["phase"] = "done"
            self._save()
            return
        now_ms = self._now_ms()
        if now_ms >= plan["end_ms"]:
            st["phase"] = "done"
            self._save()
            d = date.fromisoformat(plan["day"])
            self._notify(f"⌛ {d.month}/{d.day} 到紐約 14:00 都沒觸發，今天收工")
            return
        if now_ms >= self._next_kline_ms:                     # 每分鐘用已收盤 K 線補查漏掉的觸價
            self._next_kline_ms = now_ms + MIN
            if self._check_missed(now_ms):
                return
        px = self.ex.price()
        if px >= plan["long"]["entry"]:
            self._enter(1, px)
        elif px <= plan["short"]["entry"]:
            self._enter(-1, px)

    def _check_missed(self, now_ms: int) -> bool:
        st, plan = self.st, self.st["plan"]
        since = int(st["last_check_ms"] or plan["range_end_ms"])
        bars = [b for b in self.ex.klines(since, now_ms) if b[0] + MIN <= now_ms - 2_000]   # 只用已收盤的
        if not bars:
            return False
        le, se = plan["long"]["entry"], plan["short"]["entry"]
        for t, o, h, l, _c in bars:
            hit_l, hit_s = h >= le, l <= se
            if not (hit_l or hit_s):
                continue
            if hit_l and hit_s:                               # 同一根兩邊都碰到：開盤離高點近就先走高點
                side = 1 if (h - o) <= (o - l) else -1
            else:
                side = 1 if hit_l else -1
            if now_ms - (t + MIN) > 5 * MIN:
                st["phase"] = "done"
                self._save()
                d = date.fromisoformat(plan["day"])
                self._notify(f"⏭️ {d.month}/{d.day} 停機期間（台灣 {ms_to_tpe(t)}）已經觸發"
                             f"{'做多' if side == 1 else '做空'}，回測那時早已進場，今天跳過")
                return True
            self._enter(side, self.ex.price(), note="漏接補進")
            return True
        st["last_check_ms"] = bars[-1][0] + MIN
        self._save()
        return False

    # ── 進場 ──
    def _enter(self, side: int, px: float, note: str = ""):
        st, plan = self.st, self.st["plan"]
        L = plan["long" if side == 1 else "short"]
        trig, sl, tp, qty = L["entry"], L["sl"], L["tp"], L["qty"]
        d = date.fromisoformat(plan["day"])
        name = "做多" if side == 1 else "做空"
        if self.ex.positions():                                # 保險：已經有持倉就不重複下單
            self._notify("⚠️ 準備進場時發現已經有黃金持倉，不重複下單，改為接手")
            self._reconcile()
            return
        if not ((sl < px < tp) if side == 1 else (tp < px < sl)):
            st["phase"] = "done"
            self._save()
            self._notify(f"⏭️ {d.month}/{d.day} {name}觸發時價格 {px:,.2f} 已超出停損／停利範圍，跳過")
            return
        now_ms = self._now_ms()
        st["phase"] = "entering"
        st["pos"] = {"side": side, "trigger": trig, "sl": sl, "tp": tp, "qty": qty, "fill": None,
                     "entry_ms": now_ms, "flat_ms": plan["end_ms"], "order_id": "", "note": note,
                     "day": plan["day"]}
        self._save()
        attached, oid = True, ""
        try:
            oid = self.ex.open_market(side, qty, sl, None if self.split else tp)
        except BingXError as e:
            attached = False
            log.warning("附帶停損停利的市價單被拒（%s），改成先進場再掛保護單", e)
            self.sleep(1)
            try:
                oid = self.ex.open_market(side, qty, None, None)
            except BingXError as e2:
                st.update(phase="done", pos=None)
                self._save()
                self._notify(f"❌ {d.month}/{d.day} {name}下單被拒：{e2.code} {e2.msg}")
                return
            except OutcomeUnknown:
                pass
        except OutcomeUnknown:
            pass                                               # 交給下面查持倉確認
        pos = self._wait_position(side)
        if pos is None:
            st.update(phase="done", pos=None)
            self._save()
            self._notify(f"❌ {d.month}/{d.day} {name}送出市價單後查不到持倉（訂單 {oid or '未知'}），"
                         f"今天不再進場，請到 BingX 模擬倉確認")
            return
        P = st["pos"]
        P.update(order_id=oid, fill=pos.avg if pos.avg > 0 else px, qty=pos.qty)
        st["phase"] = "in_pos"
        if self.split:
            self._init_leg(P)
        self._save()
        ok = self._protect_split(attached) if self.split else self._ensure_protection(side, pos.qty, sl, tp)
        v = self._vol(P["entry_ms"])
        if v:
            P.update(vol=v[0], vol_b=v[1])
            self._save()
        slip = (P["fill"] - trig) * side
        tp_txt = (f"{self.cfg.part_r:g}R 出一半 {P['tp1']:,.2f}（{P['half']}）" if self.split else f"停利 {tp:,.2f}")
        self._notify(f"{'🟢' if side == 1 else '🔴'} {name}進場 {P['fill']:,.2f}"
                     f"（觸發 {trig:,.2f}，滑價 {slip:+.2f}）{'｜' + note if note else ''}\n"
                     f"數量 {pos.qty}｜停損 {sl:,.2f}｜{tp_txt}"
                     + ("" if attached else "\n（附帶停損被拒，已改用獨立掛單）")
                     + self._vol_text(P.get("kind", "首筆"), v))
        if not ok:
            self._flatten("保護單掛不上，市價平倉")

    def _wait_position(self, side: int, tries: int = 8) -> PosInfo | None:
        for i in range(tries):
            for p in self.ex.positions():
                if p.side == side:
                    return p
            if i < tries - 1:
                self.sleep(1)
        return None

    def _protected(self) -> tuple[bool, bool]:
        oo = self.ex.open_orders()
        return any(_is_sl(o.type) for o in oo), any(_is_tp(o.type) for o in oo)

    def _ensure_protection(self, side: int, qty: float, sl: float, tp: float) -> bool:
        has_sl = has_tp = False
        for i in range(5):                                     # 附帶的停損停利可能晚一兩秒才出現
            has_sl, has_tp = self._protected()
            if has_sl and has_tp:
                return True
            if i < 4:
                self.sleep(1)
        for kind, need, price in (("sl", not has_sl, sl), ("tp", not has_tp, tp)):
            if not need:
                continue
            try:
                self.ex.place_protect(side, qty, kind, price)
            except (BingXError, OutcomeUnknown) as e:
                log.warning("掛%s失敗：%s", "停損" if kind == "sl" else "停利", e)
        self.sleep(1)
        has_sl, has_tp = self._protected()
        if not (has_sl and has_tp):
            self._notify(f"🚨 停損／停利沒有掛上（停損 {'有' if has_sl else '沒有'}、"
                         f"停利 {'有' if has_tp else '沒有'}）")
        return has_sl and has_tp

    # ── 分批停利（v3）──
    def _legs(self) -> list[dict]:
        """目前持倉的各筆（第一筆、加碼的回測單），各自有自己的分批停利與停損。"""
        out = []
        P, rt = self.st.get("pos"), self.st.get("rt")
        if P and P.get("tp1") is not None:
            out.append(P)
        if rt and rt.get("mode") == "add" and rt.get("status") == "filled" and rt.get("tp1") is not None:
            out.append(rt)
        return out

    def _init_leg(self, L: dict):
        side, fill, qty = L["side"], L["fill"], L["qty"]
        risk = abs(L["trigger"] - L["sl"])
        pp, qp = self.spec.price_prec, self.spec.qty_prec
        step = 10 ** -qp
        half = math.floor(qty * self.cfg.part_frac / step + 1e-9) * step
        mn = max(self.spec.min_qty, step)
        if half < mn or qty - half < mn:
            half = qty                                        # 數量太小拆不開：整筆在 2.5R 出場
        L.update(tp1=round(fill + side * self.cfg.part_r * risk, pp), half=round(half, qp), tp1_id="",
                 tp1_done=False, part_px=None, part_qty=0.0, sl_id="", be=False, closed=False,
                 exit_px=None, exit_reason="")
        L["tp"] = L["tp1"]

    def _find_order(self, otype_ok, price: float) -> str:
        try:
            self.sleep(1)
            tol = 10 ** -self.spec.price_prec * 1.5
            for o in self.ex.open_orders():
                if otype_ok(o.type) and abs(o.stop - price) <= tol:
                    return o.order_id
        except (BingXError, OutcomeUnknown, RuntimeError) as e:
            log.warning("查掛單失敗：%s", e)
        return ""

    def _ensure_tp1(self, L: dict) -> bool:
        """確保這一筆的第一批停利單在交易所上（沒有就補掛）。回傳是否有掛著（或已成交）。"""
        if L["tp1_done"] or L["closed"]:
            return True
        if L.get("tp1_id"):
            o = self.ex.query_order(L["tp1_id"])
            s = _norm_status(o.status)
            if s in ("NEW", "PENDING", "PARTIALLYFILLED", "FILLED", "TRIGGERED"):
                return True
            L["tp1_id"] = ""                                  # 被取消了：重掛
        oid = self._find_order(_is_tp, L["tp1"])
        if not oid:
            try:
                oid = self.ex.place_reduce(L["side"], L["half"], "tp", L["tp1"])
            except BingXError as e:
                log.warning("掛分批停利失敗：%s", e)
                oid = ""
            except OutcomeUnknown:
                oid = self._find_order(_is_tp, L["tp1"])
        L["tp1_id"] = oid
        self._save()
        return bool(oid)

    def _protect_split(self, attached: bool = True) -> bool:
        """進場（或回測單成交）後：停損要看得到、每一筆的分批停利要掛上。"""
        legs = [L for L in self._legs() if not L["closed"]]
        if not legs:
            return True
        has_sl = False
        for i in range(5 if attached else 1):                 # 附帶的停損可能晚一兩秒才出現
            has_sl = any(_is_sl(o.type) for o in self.ex.open_orders())
            if has_sl:
                break
            if i < 4 and attached:
                self.sleep(1)
        if not has_sl or not attached:
            for L in legs:
                rem = round(L["qty"] - L["part_qty"], self.spec.qty_prec)
                stop = L["fill"] if L["tp1_done"] else L["sl"]
                try:
                    L["sl_id"] = self.ex.place_reduce(L["side"], rem, "sl", stop) or ""
                except (BingXError, OutcomeUnknown) as e:
                    log.warning("掛停損失敗：%s", e)
            self.sleep(1)
            has_sl = any(_is_sl(o.type) for o in self.ex.open_orders())
        tp_ok = all(self._ensure_tp1(L) for L in legs)
        self._save()
        if not has_sl:
            self._notify("🚨 停損沒有掛上")
        elif not tp_ok:
            self._error("分批停利單沒有掛上，下一輪會再補掛")
        return has_sl

    def _poll_legs(self):
        """持倉中每 4 秒：分批停利成交了沒（成交就把停損移到進場價）、哪一筆已經先出場。"""
        moved = False
        held = None                                           # 有沒有持倉（需要補掛時才查）

        def still_held(side):
            nonlocal held
            if held is None:
                held = {p.side for p in self.ex.positions()}
            return side in held

        for L in self._legs():
            if L["closed"] or L["tp1_done"]:
                continue
            if not L.get("tp1_id"):
                if still_held(L["side"]):
                    self._ensure_tp1(L)
                continue
            o = self.ex.query_order(L["tp1_id"])
            s = _norm_status(o.status)
            if s == "FILLED" or (s in ("CANCELLED", "EXPIRED") and o.qty > 0):
                L.update(tp1_done=True, part_px=o.avg or L["tp1"], part_qty=o.qty or L["half"])
                self._save()
                if L["part_qty"] < L["qty"] - 1e-9:
                    moved = True
                    rem = round(L["qty"] - L["part_qty"], self.spec.qty_prec)
                    r = (L["part_px"] - L["fill"]) * L["side"] / abs(L["trigger"] - L["sl"])
                    self._notify(f"✂️ {L.get('kind', '首筆') if L is self.st.get('pos') else RT_KIND}"
                                 f" {self.cfg.part_r:g}R 先出一半：{L['part_qty']} @ {L['part_px']:,.2f}（{r:+.2f}R）\n"
                                 f"剩下 {rem} 停損移到進場價 {L['fill']:,.2f}，紐約 14:00 平倉")
            elif s in ("CANCELLED", "EXPIRED", "FAILED", "REJECTED"):
                L["tp1_id"] = ""
                if still_held(L["side"]):                     # 持倉已經不在（停損出場時交易所會順便取消）就不補
                    self._ensure_tp1(L)
                else:
                    self._save()
        if moved:
            self._move_stops()
        for L in self._legs():                                # 某一筆的停損（多半是保本）已經先成交
            if L["closed"] or not L.get("sl_id"):
                continue
            o = self.ex.query_order(L["sl_id"])
            if _norm_status(o.status) == "FILLED":
                L.update(closed=True, exit_px=o.avg or (L["fill"] if L["tp1_done"] else L["sl"]),
                         exit_reason="保本" if L["tp1_done"] else "停損")
                if L.get("tp1_id") and not L["tp1_done"]:
                    try:
                        self.ex.cancel_order(L["tp1_id"])
                    except (BingXError, OutcomeUnknown) as e:
                        log.warning("取消分批停利失敗：%s", e)
                self._save()
                if any(x is not L and not x["closed"] for x in self._legs()):    # 最後一筆出場時由總結訊息通知
                    self._notify(f"⚪ {'回測單' if L is self.st.get('rt') else '首筆'}"
                                 f"{'剩下的部分' if L['tp1_done'] else ''}{L['exit_reason']}出場 "
                                 f"{L['exit_px']:,.2f}，另一筆繼續")

    def _move_stops(self):
        """重掛所有停損：已分批的那筆停損在進場價，還沒分批的維持原停損。"""
        legs = [L for L in self._legs() if not L["closed"]]
        if not legs:
            return
        try:
            self.ex.cancel_all(("STOP_MARKET",))             # 伺服器端取消（含看不到的附帶停損）
        except (BingXError, OutcomeUnknown) as e:
            log.warning("取消舊停損失敗：%s", e)
        ok = True
        for L in legs:
            rem = round(L["qty"] - L["part_qty"], self.spec.qty_prec)
            if rem <= 0:
                continue
            stop = L["fill"] if L["tp1_done"] else L["sl"]
            try:
                L["sl_id"] = self.ex.place_reduce(L["side"], rem, "sl", stop) or ""
            except BingXError as e:
                log.warning("掛停損失敗：%s", e)
                ok = False
            except OutcomeUnknown:
                L["sl_id"] = self._find_order(_is_sl, stop)
                ok = ok and bool(L["sl_id"])
            L["be"] = L["tp1_done"]
        self._save()
        if not ok:
            self._notify("🚨 移動停損失敗，為了安全全部平倉")
            self._flatten("停損掛不上，市價平倉")

    # ── 持倉中 ──
    def _tick_pos(self):
        P = self.st["pos"]
        if not P:                                             # 狀態檔不完整：交給對帳處理
            self.st["phase"] = "done"
            self._save()
            self._reconcile()
            return
        now_ms = self._now_ms()
        flat_due = now_ms >= P["flat_ms"]
        if now_ms < self._retry_ms or (not flat_due and now_ms < self._next_pos_ms):
            return
        self._next_pos_ms = now_ms + 4_000
        rt = self.st.get("rt")
        if rt and rt.get("mode") == "add" and rt.get("status") == "placed":
            self._poll_rt()                                   # 加碼單成交了沒、到 12:00 要不要取消
        if self.split and self.st["phase"] == "in_pos":
            self._poll_legs()
            if self.st["phase"] != "in_pos":
                return
        ps = self.ex.positions()
        if any(p.side != P["side"] for p in ps):
            self._notify("🚨 出現反方向的持倉，全部平倉")
            self._flatten("異常持倉平倉")
            return
        if not ps:
            px, why = self._find_exit()
            self._cleanup_orders()
            self._record(px, why)
            return
        if flat_due:
            self._flatten("收盤平倉")

    def _find_exit(self) -> tuple[float, str]:
        P = self.st["pos"]
        close_side = "SELL" if P["side"] == 1 else "BUY"
        now_ms = self._now_ms()
        try:
            orders = self.ex.all_orders(P["entry_ms"] - 2 * MIN, now_ms)
        except Exception as e:            # noqa: BLE001
            log.warning("查歷史訂單失敗：%s", e)
            orders = []
        skip = {str(P.get("order_id"))}
        for L in self._legs():                                # 分批停利、已經先出場那一筆的停損：不是最後的出場
            if L.get("tp1_done") and L.get("tp1_id"):
                skip.add(str(L["tp1_id"]))
            if L.get("closed") and L.get("sl_id"):
                skip.add(str(L["sl_id"]))
        cands = [o for o in orders if o.status == "FILLED" and o.side == close_side and o.avg > 0
                 and o.order_id not in skip and o.time_ms >= P["entry_ms"] - 5_000]
        if cands:
            o = max(cands, key=lambda x: x.time_ms)
            why = ("停利" if _is_tp(o.type) else "停損" if _is_sl(o.type)
                   else "強制平倉" if "LIQ" in o.type else "市價平倉")
            return o.avg, why
        px = self.ex.price()
        near_tp = abs(px - P["tp"]) < abs(px - P["sl"])
        return px, ("停利（推估）" if near_tp else "停損（推估）")

    def _cleanup_orders(self, keep: str | None = None):
        """取消殘留掛單；還在等成交的回測單（12:00 前）會保留。"""
        keep = self._rt_keep() if keep is None else keep
        try:
            if keep:
                self.ex.cancel_all(PROTECT_TYPES)             # 只清停損停利類（含看不到的附帶單），保留限價回測單
            else:
                self.ex.cancel_all()
        except (BingXError, OutcomeUnknown) as e:
            log.warning("取消剩餘掛單失敗：%s", e)

    def _flatten(self, reason: str):
        P = self.st["pos"]
        try:
            self.ex.close_all()
        except (BingXError, OutcomeUnknown) as e:
            log.warning("一鍵平倉失敗：%s", e)
        gone = self._wait_flat()
        if not gone:
            for p in self.ex.positions():
                try:
                    self.ex.close_market(p.side, p.qty)
                except (BingXError, OutcomeUnknown) as e:
                    log.warning("市價平倉失敗：%s", e)
            gone = self._wait_flat()
        if not gone:
            self._retry_ms = self._now_ms() + 30_000
            self._error("平倉失敗，30 秒後再試；也可以直接到 BingX 模擬倉手動平倉")
            return
        if P is None:                                         # 接手失敗的未知持倉
            self._cleanup_orders()
            return
        px, why = self._find_exit()
        if why not in ("停利", "停損"):                        # 剛好同時碰到停損停利就以交易所紀錄為準
            why = reason
        self._cleanup_orders()
        self._record(px, why)

    def _wait_flat(self, tries: int = 8) -> bool:
        for i in range(tries):
            if not self.ex.positions():
                return True
            if i < tries - 1:
                self.sleep(1)
        return False

    # ── 回測單：方向成立後在突破價等回測 ──
    def _rt_keep(self) -> str:
        rt = self.st.get("rt")
        if rt and rt.get("status") == "placed" and self._now_ms() < rt["cancel_ms"]:
            return str(rt.get("order_id") or "")
        return ""

    def _maybe_retest(self):
        st, c = self.st, self.cfg
        plan = st.get("plan")
        if not plan or st.get("rt_checked") == plan["day"]:
            return
        d = date.fromisoformat(plan["day"])
        t_start = ny_dt(d, c.rt_start)
        ny = self.now.astimezone(NY)
        if ny < t_start + timedelta(seconds=20):
            return
        def done():                                           # 一天只判斷一次
            st["rt_checked"] = plan["day"]
            self._save()

        if ny >= t_start + timedelta(minutes=15) or st["stopped"]:
            return done()                                     # 停機錯過判斷時間：今天不做
        start_ms = to_ms(t_start)
        P, first = st.get("pos"), st.get("first")
        if st["phase"] == "in_pos" and P and P.get("kind", "首筆") == "首筆" and P["entry_ms"] < start_ms:
            side, mode, why = P["side"], "add", "第一筆還在場內，價格在突破價外面"
        elif (st["phase"] == "done" and first and first.get("day") == plan["day"]
              and (first.get("reason") == "停利" or first.get("tp1")) and first.get("exit_ms", start_ms) < start_ms):
            side, mode, why = first["side"], "fresh", "第一筆已經停利" if first.get("reason") == "停利" else "第一筆已經分批停利"
        else:
            return done()
        L = plan["long" if side == 1 else "short"]
        px = self._price_before(start_ms)                     # 跟回測一樣用 08:00 前最後一根 1 分 K 收盤；失敗下一輪再判斷
        done()
        if not (px - L["entry"]) * side > 0:
            return                                            # 價格在突破價裡面：方向不算成立，不掛
        if self.split and mode == "add":
            ref = P["fill"] if abs(P["fill"] - L["entry"]) > L["entry"] * 0.0002 else L["entry"]
            if not (px - ref) * side > 0:
                return                                        # 第一筆還沒賺（跳空成交才用成交價，幾毛錢滑價不算）：方向不算成立
        attached, oid = True, ""
        try:
            oid = self.ex.open_limit(side, L["qty"], L["entry"], L["sl"], None if self.split else L["tp"])
        except BingXError as e:
            log.warning("回測單附帶停損停利被拒（%s），改成成交後再補保護單", e)
            attached = False
            try:
                oid = self.ex.open_limit(side, L["qty"], L["entry"], None, None)
            except BingXError as e2:
                self._notify(f"⚠️ 回測單掛單失敗：{e2.code} {e2.msg}")
                return
            except OutcomeUnknown:
                oid = ""
        except OutcomeUnknown:
            oid = ""
        if not oid:
            oid = self._find_limit(side, L["entry"])
            if not oid:
                self._notify("⚠️ 回測單送出後沒有確認，也查不到掛單，今天不做回測單")
                return
        st["rt"] = {"mode": mode, "side": side, "order_id": oid, "trigger": L["entry"], "sl": L["sl"],
                    "tp": L["tp"], "qty": L["qty"], "status": "placed", "attached": attached,
                    "cancel_ms": to_ms(ny_dt(d, c.rt_cancel)), "fill": None, "fill_qty": 0.0,
                    "fill_ms": None, "day": plan["day"]}
        if mode == "fresh":
            st["phase"] = "rt_wait"
        self._save()
        tpn = f"{self.cfg.part_r:g}R 出一半約" if self.split else "停利"
        self._notify(f"🔁 方向成立（{why}）→ 在 {L['entry']:,.2f} 掛{'多' if side == 1 else '空'}單等回測\n"
                     f"停損 {L['sl']:,.2f}｜{tpn} {L['tp']:,.2f}｜數量 {L['qty']}｜"
                     f"台灣 {ms_to_tpe(st['rt']['cancel_ms'])} 前沒成交就取消")

    def _price_before(self, t_ms: int) -> float:
        bars = [b for b in self.ex.klines(t_ms - 10 * MIN, t_ms) if b[0] + MIN <= t_ms]
        return bars[-1][4] if bars else self.ex.price()

    def _find_limit(self, side: int, price: float) -> str:
        """下單結果不明時，從掛單清單找回剛剛的限價單。"""
        try:
            self.sleep(1)
            want = "BUY" if side == 1 else "SELL"
            for o in self.ex.open_orders():
                if o.type == "LIMIT" and o.side == want and abs(o.price - price) <= 10 ** -self.spec.price_prec:
                    return o.order_id
        except (BingXError, OutcomeUnknown, RuntimeError) as e:
            log.warning("查掛單失敗：%s", e)
        return ""

    def _poll_rt(self):
        rt = self.st.get("rt")
        if not rt or rt.get("status") != "placed":
            return
        o = self.ex.query_order(rt["order_id"])
        s = _norm_status(o.status)
        if s == "FILLED":
            self._rt_filled(o.avg or rt["trigger"], o.qty or rt["qty"])
            return
        if s in ("CANCELLED", "EXPIRED", "FAILED", "REJECTED"):
            if o.qty > 0:
                self._rt_filled(o.avg or rt["trigger"], o.qty)
            else:
                self._rt_cancelled("⚠️ 回測單被交易所取消")
            return
        if self._now_ms() < rt["cancel_ms"]:
            return                                            # 還在等
        try:
            self.ex.cancel_order(rt["order_id"])
        except (BingXError, OutcomeUnknown) as e:
            log.warning("取消回測單失敗：%s", e)
        o2 = self.ex.query_order(rt["order_id"])
        if o2.qty > 0:
            self._rt_filled(o2.avg or rt["trigger"], o2.qty)  # 部分成交：剩下的已取消
        elif _norm_status(o2.status) in ("CANCELLED", "EXPIRED", "FAILED", "REJECTED"):
            self._rt_cancelled("⌛ 回測單到 12:00 沒成交，已取消")
        else:
            self._error("回測單取消失敗，下一輪再試")

    def _rt_cancelled(self, msg: str):
        st = self.st
        st["rt"]["status"] = "cancelled"
        if st["phase"] == "rt_wait":
            st["phase"] = "done"
        self._save()
        self._notify(msg)

    def _rt_filled(self, fill: float, qty: float):
        st, rt = self.st, self.st["rt"]
        side = rt["side"]
        rt.update(status="filled", fill=fill, fill_qty=qty, fill_ms=self._now_ms())
        mode = rt["mode"]
        if mode == "fresh":
            plan = st.get("plan")
            flat_ms = plan["end_ms"] if plan else to_ms(ny_dt(date.fromisoformat(rt["day"]), self.cfg.trade_end))
            st["pos"] = {"side": side, "trigger": rt["trigger"], "sl": rt["sl"], "tp": rt["tp"], "qty": qty,
                         "fill": fill, "entry_ms": rt["fill_ms"], "flat_ms": flat_ms, "order_id": rt["order_id"],
                         "note": "", "kind": RT_KIND, "day": rt["day"]}
            rt["status"] = "converted"
            st["phase"] = "in_pos"
            if self.split:
                self._init_leg(st["pos"])
        elif self.split:
            rt["qty"] = qty
            self._init_leg(rt)
        v = self._vol(rt["fill_ms"])
        if v:
            (st["pos"] if mode == "fresh" else rt).update(vol=v[0], vol_b=v[1])
        self._save()
        slip = (fill - rt["trigger"]) * side
        self._notify(f"{'🟢' if side == 1 else '🔴'} 回測單成交 {fill:,.2f}（{'新倉' if mode == 'fresh' else '加碼'}，"
                     f"掛單價 {rt['trigger']:,.2f}，差 {slip:+.2f}）｜數量 {qty}" + self._vol_text(RT_KIND, v))
        mine = [p for p in self.ex.positions() if p.side == side]
        if not mine:
            return                                            # 成交後已經出場：下一輪會補記錄
        if self.split:
            L = st["pos"] if mode == "fresh" else rt
            if not rt.get("attached", True):
                try:
                    L["sl_id"] = self.ex.place_reduce(side, L["qty"], "sl", L["sl"]) or ""
                except (BingXError, OutcomeUnknown) as e:
                    log.warning("回測單補停損失敗：%s", e)
            if not self._protect_split(True):
                self._flatten("保護單掛不上，市價平倉")
            return
        if not rt.get("attached", True):
            for kind, price in (("sl", rt["sl"]), ("tp", rt["tp"])):
                try:
                    self.ex.place_protect(side, mine[0].qty, kind, price)
                except (BingXError, OutcomeUnknown) as e:
                    log.warning("回測單補保護單失敗：%s", e)
        if not self._ensure_protection(side, mine[0].qty, rt["sl"], rt["tp"]):
            self._flatten("保護單掛不上，市價平倉")

    def _tick_rt_wait(self):
        st = self.st
        now_ms = self._now_ms()
        if now_ms < self._next_pos_ms:
            return
        self._next_pos_ms = now_ms + 4_000
        rt = st.get("rt")
        if not rt or rt.get("status") != "placed":
            st["phase"] = "done"
            self._save()
            return
        self._poll_rt()
        if st["phase"] != "rt_wait":
            return
        ps = self.ex.positions()
        mine = [p for p in ps if p.side == rt["side"]]
        if mine and len(ps) == 1:                             # 已經有持倉但訂單狀態還沒更新
            self._rt_filled(mine[0].avg, mine[0].qty)
        elif ps:
            self._notify("⚠️ 等回測單時發現不認得的持倉，開始對帳")
            self._reconcile()

    # ── 記錄 ──
    def _csv_write(self, row: dict):
        try:
            if os.path.exists(self.csv_path):
                with open(self.csv_path, encoding="utf-8-sig", newline="") as fh:
                    header = next(csv.reader(fh), [])
                if header != list(row):
                    if header and list(row)[:len(header)] == header:      # 只是後面多了新欄位：舊紀錄搬進新格式
                        with open(self.csv_path, encoding="utf-8-sig", newline="") as fh:
                            old = list(csv.DictReader(fh))
                        tmp = self.csv_path + ".tmp"
                        with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
                            w = csv.DictWriter(fh, fieldnames=list(row))
                            w.writeheader()
                            for r in old:
                                w.writerow({k: r.get(k, "") for k in row})
                        os.replace(tmp, self.csv_path)
                    else:                                     # 欄位不一樣：另存，避免欄位錯亂
                        os.replace(self.csv_path, self.csv_path.replace(".csv", f"_old_{int(time.time())}.csv"))
            new = not os.path.exists(self.csv_path)
            with open(self.csv_path, "a", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, fieldnames=list(row))
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError as e:
            log.warning("寫交易紀錄失敗：%s", e)

    def _first_logged(self, day: str) -> bool:
        """交易紀錄裡今天是否已經有一筆首筆（狀態檔不見時，用來判斷接手的持倉是不是回測單）。"""
        try:
            with open(self.csv_path, encoding="utf-8-sig", newline="") as fh:
                return any(r.get("日期") == day and r.get("類型", "首筆") == "首筆" for r in csv.DictReader(fh))
        except OSError:
            return False

    def _log_trade(self, P: dict, kind: str, exit_px: float, reason: str, eq: float) -> str:
        st = self.st
        side = P["side"]
        fill = P["fill"] or exit_px
        risk = abs(P["trigger"] - P["sl"])
        q, pq = P["qty"], min(P.get("part_qty") or 0.0, P["qty"])
        ppx = P.get("part_px") or exit_px
        gross = ((ppx - fill) * pq + (exit_px - fill) * (q - pq)) * side      # 分批：先出的那批＋剩下的
        r_mult = gross / (q * risk) if risk > 0 and q > 0 else 0.0
        slip = (fill - P["trigger"]) * side
        now_ms = self._now_ms()
        st["n"] += 1
        st["wins"] += 1 if r_mult > 0 else 0
        st["sum_r"] += r_mult
        if kind == RT_KIND:
            st["n_rt"] += 1
            st["wins_rt"] += 1 if r_mult > 0 else 0
            st["sum_r_rt"] += r_mult
        else:
            st["sum_slip"] += slip                            # 滑價只統計突破進場
        vb = P.get("vol_b")
        ev = VOL_EV.get(kind, VOL_EV["首筆"]).get(vb) if vb else None
        if vb:
            c = st.setdefault("vb", {}).setdefault(vb, [0, 0.0])
            c[0] += 1
            c[1] += r_mult
        self._csv_write({
            "日期": P.get("day"), "類型": kind, "方向": "多" if side == 1 else "空", "備註": P.get("note", ""),
            "觸發價": P["trigger"], "成交價": round(fill, 4), "滑價": round(slip, 4),
            "停損": P["sl"], "停利": P["tp"], "數量": P["qty"],
            "分批數量": round(pq, 4), "分批價": round(ppx, 4) if pq else "", "出場價": round(exit_px, 4),
            "出場原因": reason, "R": round(r_mult, 3), "毛損益": round(gross, 2),
            "進場時間(台灣)": ms_to_tpe(P["entry_ms"]), "出場時間(台灣)": ms_to_tpe(now_ms),
            "出場後權益": round(eq, 2), "波動擴張": P.get("vol") or "", "波動區間": vb or "",
            "回測期望值": ev[0] if ev else ""})
        icon = "✅" if r_mult > 0 else "❌" if r_mult < 0 else "➖"
        return (f"{icon} {kind}｜{reason}出場 {exit_px:,.2f}｜{r_mult:+.2f}R｜{gross:+,.2f}\n"
                f"   進場 {fill:,.2f}（{'掛單價' if kind == RT_KIND else '觸發'} {P['trigger']:,.2f}，"
                f"差 {slip:+.2f}）｜持倉 {_dur(now_ms - P['entry_ms'])}")

    def _record(self, exit_px: float, reason: str):
        st, P = self.st, self.st["pos"]
        rt = st.get("rt")
        if rt and rt.get("mode") == "add" and rt.get("status") == "placed":
            try:
                self._poll_rt()                               # 出場前最後確認一次加碼單有沒有成交
            except Exception as e:        # noqa: BLE001
                log.warning("查回測單失敗：%s", e)
        try:
            eq = self.ex.equity()
        except Exception:                 # noqa: BLE001
            eq = float("nan")
        kind = P.get("kind", "首筆")

        def leg_exit(L):
            px, why = (L["exit_px"], L["exit_reason"]) if L.get("closed") else (exit_px, reason)
            if L.get("tp1_done") and why == "停損":
                why = "保本"
            if L.get("tp1_done") and (L.get("part_qty") or 0) < L["qty"] - 1e-9:
                why = f"{self.cfg.part_r:g}R出半→{why}"
            return px, why

        px1, why1 = leg_exit(P)
        lines = [self._log_trade(P, kind, px1, why1, eq)]
        if rt and rt.get("mode") == "add" and rt.get("status") == "filled" and kind == "首筆":
            add = {"side": rt["side"], "trigger": rt["trigger"], "sl": rt["sl"], "tp": rt["tp"],
                   "qty": rt["fill_qty"], "fill": rt["fill"], "entry_ms": rt["fill_ms"], "note": "加碼",
                   "day": rt["day"], "part_qty": rt.get("part_qty"), "part_px": rt.get("part_px"),
                   "tp1_done": rt.get("tp1_done"), "closed": rt.get("closed"), "exit_px": rt.get("exit_px"),
                   "exit_reason": rt.get("exit_reason"), "vol": rt.get("vol"), "vol_b": rt.get("vol_b")}
            px2, why2 = leg_exit(add)
            lines.append(self._log_trade(add, RT_KIND, px2, why2, eq))
            rt["status"] = "done"
        if kind == "首筆":
            st["first"] = {"side": P["side"], "reason": reason, "day": P.get("day"), "exit_ms": self._now_ms(),
                           "tp1": bool(P.get("tp1_done"))}
        st["pos"] = None
        if st["n"] >= self.cfg.max_trades:
            st["stopped"] = True
        if rt and rt.get("status") == "placed" and self._now_ms() < rt["cancel_ms"] and not st["stopped"]:
            rt["mode"] = "fresh"                              # 第一筆先出場：回測單繼續掛著，成交就是新倉
            st["phase"] = "rt_wait"
        else:
            if rt and rt.get("status") == "placed":
                try:
                    self.ex.cancel_order(rt["order_id"])
                    rt["status"] = "cancelled"
                except (BingXError, OutcomeUnknown) as e:
                    log.warning("取消回測單失敗：%s", e)
            st["phase"] = "done"
        self._save()
        n = st["n"]
        nf = n - st["n_rt"]
        stats = (f"📊 累計 {n}/{self.cfg.max_trades} 筆｜勝率 {st['wins'] / n:.0%}｜平均 {st['sum_r'] / n:+.2f}R"
                 + (f"｜突破平均滑價 {st['sum_slip'] / nf:+.2f}" if nf else "")
                 + (f"\n   其中回測單 {st['n_rt']} 筆｜勝率 {st['wins_rt'] / st['n_rt']:.0%}｜"
                    f"平均 {st['sum_r_rt'] / st['n_rt']:+.2f}R" if st["n_rt"] else "")
                 + self._vb_text()
                 + f"\n   權益 {eq:,.2f}")
        self._notify("\n".join(lines) + "\n" + stats)
        if st["stopped"]:
            self._notify(f"🏁 已滿 {self.cfg.max_trades} 筆，停止下新單。交易紀錄在 {self.csv_path}")

    # ── 對帳：開機、異常時，以交易所實況為準 ──
    def _sanity(self):
        now_ms = self._now_ms()
        if now_ms < self._next_sanity_ms:
            return
        self._next_sanity_ms = now_ms + 5 * MIN
        if self.ex.positions():
            self._notify("⚠️ 空手狀態卻發現黃金持倉，開始對帳")
            self._reconcile()

    def _reconcile(self):
        st = self.st
        ps = self.ex.positions()
        P = st.get("pos")
        rt = st.get("rt")
        if len(ps) > 1:
            self._notify("🚨 同時有多空兩邊的黃金持倉，全部平倉")
            st["pos"] = None
            self._flatten("異常持倉平倉")
            st.update(phase="done", pos=None)
            self._save()
            return
        if ps:
            p = ps[0]
            if P and st["phase"] in ("in_pos", "entering") and P["side"] == p.side:
                was_entering = st["phase"] == "entering"
                inited = self.split and P.get("tp1") is not None
                if not (rt and rt.get("mode") == "add" and rt.get("status") == "filled") and not inited:
                    P["qty"] = p.qty                          # 有加碼、或已經在分批管理時不覆蓋
                if not P.get("fill"):
                    P["fill"] = p.avg
                st["phase"] = "in_pos"
                if self.split and not inited:
                    self._init_leg(P)
                self._save()
                if was_entering:
                    ok = self._protect_split(True) if self.split else self._ensure_protection(p.side, p.qty, P["sl"], P["tp"])
                    if not ok:
                        self._flatten("保護單掛不上，市價平倉")
                return
            if st["phase"] == "rt_wait" and rt and rt.get("status") == "placed" and rt["side"] == p.side:
                self._rt_filled(p.avg, p.qty)                 # 停機期間回測單成交了
                return
            self._adopt(p)
            return
        # 沒有持倉
        self._cleanup_orders()                                # 殘留掛單全部取消（還在等的回測單除外）
        if st["phase"] == "in_pos" and P:
            self._notify("🔁 停機期間持倉已經出場，補記錄")
            px, why = self._find_exit()
            self._record(px, why)
        elif st["phase"] == "entering":
            st.update(phase="done", pos=None)
            self._save()
            self._notify("⚠️ 上次進場沒有確認成交，今天不再進場，請到 BingX 模擬倉確認")

    def _adopt(self, p: PosInfo):
        """接手不認得的持倉（通常是重新部署後狀態檔不見了）。"""
        st = self.st
        st["rt"] = None
        oo = self.ex.open_orders()
        sl = next((o.stop for o in oo if _is_sl(o.type) and o.stop > 0), None)
        tp = next((o.stop for o in oo if _is_tp(o.type) and o.stop > 0), None)
        if sl is None:
            self._notify(f"🚨 發現沒有停損的黃金持倉（{'多' if p.side == 1 else '空'} {p.qty}），市價平倉")
            st["pos"] = None
            self._flatten("無停損持倉平倉")
            st.update(phase="done", pos=None)
            self._save()
            return
        ny = self.now.astimezone(NY)
        d = ny.date()
        trig = p.avg
        orig_sl = None
        if d.weekday() < 5 and ny_dt(d, self.cfg.range_end) + timedelta(seconds=20) <= ny < ny_dt(d, self.cfg.trade_end):
            try:
                plan, _ = self._compute_plan(d)               # 用今天的區間還原觸發價
                if plan:
                    trig = plan["long" if p.side == 1 else "short"]["entry"]
                    orig_sl = plan["long" if p.side == 1 else "short"]["sl"]
                    tp = tp if tp is not None else plan["long" if p.side == 1 else "short"]["tp"]
            except Exception as e:        # noqa: BLE001
                log.warning("還原計畫失敗：%s", e)
        if tp is None:
            tp = p.avg + (p.avg - sl) * self.cfg.rr
        kind = RT_KIND if self._first_logged(d.isoformat()) else "首筆"   # 今天首筆已經記過 → 這筆是回測單
        st.update(day=d.isoformat(), phase="in_pos", plan=None, rt_checked=d.isoformat(), pos={
            "side": p.side, "trigger": trig, "sl": sl, "tp": tp, "qty": p.qty, "fill": p.avg,
            "entry_ms": self._now_ms(), "flat_ms": to_ms(ny_dt(d, self.cfg.trade_end)),
            "order_id": "", "note": "重啟接手", "day": d.isoformat(), "kind": kind})
        if self.split:
            L = st["pos"]
            if abs(sl - p.avg) <= abs(p.avg) * 0.0003:        # 停損已經在進場價：分批已經出過了
                L["sl"] = orig_sl if orig_sl is not None else p.avg - p.side * abs(p.avg) * 0.003   # 原本的停損（算 R 用）
                self._init_leg(L)
                L.update(tp1_done=True, be=True, note="重啟接手（分批已出，只記剩下的）")
            else:
                self._init_leg(L)
                tp_o = next((o for o in oo if _is_tp(o.type) and o.stop > 0), None)
                if tp_o is not None:
                    L.update(tp1=tp_o.stop, tp1_id=tp_o.order_id, tp=tp_o.stop)
                else:
                    self._ensure_tp1(L)
        self._save()
        self._notify(f"🔁 接手持倉（{kind}）：{'多' if p.side == 1 else '空'} {p.qty} @ {p.avg:,.2f}｜"
                     f"停損 {sl:,.2f}｜停利 {tp:,.2f}｜台灣 {ms_to_tpe(st['pos']['flat_ms'])} 前平倉")

    # ── 給 Telegram 指令用（可選）──
    def status_text(self) -> str:
        st = self.st
        n = st["n"]
        s = [f"階段：{st['phase']}｜交易日：{st['day']}"]
        if st.get("pos"):
            P = st["pos"]
            s.append(f"持倉（{P.get('kind', '首筆')}）：{'多' if P['side'] == 1 else '空'} {P['qty']} @ {P.get('fill')}"
                     f"｜停損 {P['fill'] if P.get('be') else P['sl']}｜停利 {P['tp']}"
                     + ("｜已分批" if P.get("tp1_done") else ""))
        rt = st.get("rt")
        if rt and rt.get("status") in ("placed", "filled"):
            s.append(f"回測單：{'等成交' if rt['status'] == 'placed' else '已成交'} @ {rt['trigger']}")
        if n:
            s.append(f"累計 {n}/{self.cfg.max_trades} 筆｜勝率 {st['wins'] / n:.0%}｜平均 {st['sum_r'] / n:+.2f}R"
                     + (f"｜其中回測單 {st['n_rt']} 筆" if st["n_rt"] else ""))
        return "\n".join(s)


# ════════════════════════════ 啟動 ════════════════════════════
_lock = threading.Lock()
_thread: threading.Thread | None = None
BOT: LondonBot | None = None


def start_in_background() -> threading.Thread | None:
    """在背景執行緒啟動；任何問題都只記錄，不會讓你原本的機器人當掉。"""
    global _thread, BOT
    try:
        with _lock:
            if _thread is not None and _thread.is_alive():
                return _thread
            if _env("LB_ENABLED", default="1").lower() in ("0", "false", "no", "off"):
                log.info("倫敦突破模組已停用（LB_ENABLED=0）")
                return None
            if not logging.getLogger().handlers:
                logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
            log.setLevel(logging.INFO)
            if requests is None:
                log.error("倫敦突破模組沒有啟動：requirements.txt 要有 requests")
                return None
            if NY is None:
                log.error("倫敦突破模組沒有啟動：requirements.txt 要加一行 tzdata")
                return None
            cfg = Cfg.from_env()
            BOT = LondonBot(cfg, BingX(cfg.api_key, cfg.secret), Telegram(cfg.tg_token, cfg.tg_chat))
            _thread = threading.Thread(target=BOT.run_forever, name="london_bot", daemon=True)
            _thread.start()
            return _thread
    except Exception as e:                # noqa: BLE001
        log.error("倫敦突破模組沒有啟動：%s", e)
        return None


if __name__ == "__main__":               # 單獨執行：python london_bot.py
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if requests is None or NY is None:
        raise SystemExit("請先 pip install requests tzdata")
    _cfg = Cfg.from_env()
    LondonBot(_cfg, BingX(_cfg.api_key, _cfg.secret), Telegram(_cfg.tg_token, _cfg.tg_chat),
              startup_delay=0).run_forever()
