"""
multi_agent_orchestrator.py  — v3 (fixes HOLD-forever + low confidence)

Root-cause fixes applied:
  1. Agent1 is now seeded from a real yfinance M1 DataFrame so
     indicators are non-flat from the first decision tick.
  2. Confidence fusion: when RL table is fresh (not experienced),
     Agent1's confidence is used directly — the RL vote is only
     counted toward the direction, not the magnitude.
  3. CONFIDENCE_THRESHOLD default lowered to 0.62 in settings.py.

Run: python multi_agent_orchestrator.py
"""

import asyncio
import logging
import os
import sys
import time
from datetime import datetime
from typing import Dict, List
import shutil
from pathlib import Path
import numpy as np

sys.path.insert(0, os.path.dirname(__file__))

from config import settings
from bot.risk import RiskManager, TradeRecord
from bot.browser import OlymtradeBot
from models.predictor import Signal
from agents.agent_multi_timeframe import MultiTimeframeAgent
from agents.agent_rl_learning import RLFeedbackAgent
from agents.agent_pipeline_supervisor import PipelineSupervisorAgent
from agents.agent_regime_detector import RegimeDetector
from agents.agent_asset_selector import AssetSelectorAgent

def _rotate_daily_log(log_path: str):
    if not os.path.exists(log_path):
        return

    archive_dir = settings.LOG_ARCHIVE_DIR
    os.makedirs(archive_dir, exist_ok=True)

    today = datetime.now().date()
    file_date = datetime.fromtimestamp(os.path.getmtime(log_path)).date()
    if file_date < today:
        archive_name = f"multi_agent_system_{file_date.strftime(settings.LOG_DATE_FORMAT)}.log"
        archive_path = os.path.join(archive_dir, archive_name)
        if os.path.exists(archive_path):
            archive_name = f"multi_agent_system_{file_date.strftime(settings.LOG_DATE_FORMAT)}_{int(time.time())}.log"
            archive_path = os.path.join(archive_dir, archive_name)
        os.rename(log_path, archive_path)
        print(f"[Setup] Archived previous log to {archive_path}")

os.makedirs(settings.LOG_DIR, exist_ok=True)
log_file = os.path.join(settings.LOG_DIR, "multi_agent_system.log")
_rotate_daily_log(log_file)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            log_file,
            encoding="utf-8",
        ),
    ],
)
log = logging.getLogger("multi_agent_orchestrator")


class MultiAgentTradingSystem:
    TICK_INTERVAL     = 1.0
    # ✓ FIX: Reduced from 15.0 to 5.0 seconds for more frequent trading opportunities
    DECISION_INTERVAL = 5.0
    ASSET_CHECK_EVERY = settings.ASSET_SCAN_INTERVAL

    def __init__(self):
        self.bot        = OlymtradeBot()
        self.risk       = RiskManager()
        self.asset_selector = AssetSelectorAgent()
        self.agent1     = MultiTimeframeAgent(settings.ASSET)
        self.agent2     = RLFeedbackAgent(settings.MODEL_DIR)
        self.regime     = RegimeDetector()
        self.supervisor = PipelineSupervisorAgent(
            self.bot, self.risk, self.agent1, self.agent2,
            asset_selector=self.asset_selector,
        )
        self.active_trades: List[Dict] = []
        self.running = False
        self._last_decision_ts: float  = 0.0
        self._last_asset_check_ts: float = 0.0
        self._current_asset: str       = settings.ASSET
        self._wins = self._total = 0
        self._bg_tasks: List[asyncio.Task] = []

    # ── Consensus Scoring ──────────────────────────────────────────
    def _calculate_consensus_score(self, tf_state: dict, signal_direction: str) -> float:
        """
        Measures how aligned the votes are for the given signal.
        Returns ratio of votes supporting signal / total active TFs.
        
        Example:
        - 4/4 BUY votes → consensus = 1.0 (100%)
        - 2/4 BUY votes → consensus = 0.5 (50%)
        - 1/4 BUY votes → consensus = 0.25 (25%)
        """
        if not tf_state:
            return 0.0
        
        supporting_votes = 0
        total_tfs = 0
        
        for tf, data in tf_state.items():
            if isinstance(data, dict) and "vote" in data:
                vote = data.get("vote", "N")
                total_tfs += 1
                if vote == signal_direction:
                    supporting_votes += 1
        
        if total_tfs == 0:
            return 0.0
        
        return supporting_votes / total_tfs

    # ── Confidence fusion ────────────────────────────────────────
    def _combine_confidences(self, a1_conf: float, rl_conf: float,
                              rl_experienced: bool, consensus: float) -> float:
        """
        When RL is experienced (≥10 state visits) → 70/30 weighted blend.
        When RL is fresh → use Agent1's confidence directly (RL just
        confirmed the direction).
        
        ✓ FIX: Apply consensus discount — weak state agreement reduces confidence
        - At 100% consensus: multiply by 1.0 (no discount)
        - At 50% consensus: multiply by 0.75
        - At 25% consensus: multiply by 0.625
        """
        if rl_experienced:
            # Both experienced — average them more aggressively
            fused = 0.75 * a1_conf + 0.25 * rl_conf
            if a1_conf >= 0.70 and rl_conf >= 0.65:
                fused = min(0.97, fused + 0.03)
        else:
            # Fresh RL — trust technical analysis fully, but boost if RL agrees
            if abs(a1_conf - rl_conf) < 0.1:
                # RL confidence is close to A1 → boost combined confidence
                fused = max(a1_conf, rl_conf) * 1.02
            else:
                fused = a1_conf
        
        # ✓ FIX: Apply consensus discount
        # consensus * 0.5 + 0.5 maps: 1.0→1.0, 0.5→0.75, 0.25→0.625
        consensus_discount = consensus * 0.5 + 0.5
        fused = fused * consensus_discount
        
        fused = min(0.99, max(0.50, fused))  # Clamp between 50%-99%
        log.debug(f"[Fusion] a1={a1_conf:.2%} rl={rl_conf:.2%} consensus={consensus:.1%} "
                  f"discount={consensus_discount:.2%} exp={rl_experienced} → {fused:.2%}")
        return fused

    # ── Price with fallback ──────────────────────────────────────
    async def _get_price(self) -> float:
        price = await self.bot.get_current_price()
        if price and price > 0:
            return price
        try:
            from data.fetcher import fetch_candles
            df = fetch_candles(self._current_asset, "M1", n=5)
            if not df.empty:
                return float(df["close"].iloc[-1])
        except Exception:
            pass
        b = self.agent1.builders.get(60)
        if b and len(b) > 0:
            return float(b.get_closes()[-1])
        return 1.1000

    # ── Setup ────────────────────────────────────────────────────
    async def setup(self) -> bool:
        log.info("═" * 70)
        log.info("  Multi-Agent OlympTrade System  |  v3")
        log.info(f"  Asset: {settings.ASSET} | Mode: {settings.TRADE_MODE}")
        log.info(f"  Confidence gate: {settings.CONFIDENCE_THRESHOLD:.0%}")
        log.info("═" * 70)

        self.agent2.learn_from_logs(self.risk.journal_path)
        # Backup existing Q-table on startup to preserve previous policy
        try:
            qpath = Path(self.agent2.qtable_path)
            if qpath.exists():
                bdir = Path(settings.MODEL_DIR) / "backups"
                bdir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                dst = bdir / f"rl_qtable_{stamp}.json"
                shutil.copyfile(qpath, dst)
                log.info(f"[Setup] Q-table backed up to {dst}")
        except Exception as e:
            log.warning(f"[Setup] Q-table backup failed: {e}")

        # ── Asset selector startup ─────────────────────────────────
        self.asset_selector = AssetSelectorAgent(trade_history=self.risk.asset_stats)

        await self.bot.start()
        if not await self.bot.login():
            log.error("Login failed — stopping.")
            await self.bot.stop()
            return False

        self._current_asset = await self.supervisor.ensure_best_asset()
        log.info(f"Active asset: {self._current_asset}")

        # ── Seed Agent1 from real yfinance M1 data (not synthetic) ──
        try:
            from data.fetcher import fetch_candles
            log.info("[Setup] Fetching M1 history to seed indicators...")
            # ✓ FIX: Fetch only 30 candles instead of 120 for faster startup
            df = fetch_candles(self._current_asset, "M1", n=30)
            if not df.empty:
                self.agent1.seed_from_dataframe(df)
                log.info(f"[Setup] Seeded with {len(df)} M1 candles")
            else:
                raise ValueError("Empty dataframe")
        except Exception as e:
            log.warning(f"[Setup] yfinance seed failed ({e}) — using bootstrap")
            base_price = await self._get_price()
            # ✓ FIX: Reduced bootstrap ticks from 200 to 100 for faster startup
            self.agent1.bootstrap(base_price, n_ticks=100)

        log.info("Setup complete — entering trading loop.")
        # Start background tasks: periodic qtable backups and daily training
        self._bg_tasks.append(asyncio.create_task(self._periodic_qtable_backup(interval_s=3600)))
        self._bg_tasks.append(asyncio.create_task(self._daily_replay_and_save()))
        log.info("═" * 70)
        return True

    async def _periodic_qtable_backup(self, interval_s: int = 3600):
        """Periodically copy the RL qtable to a timestamped backup file."""
        while True:
            try:
                await asyncio.sleep(interval_s)
                src = Path(self.agent2.qtable_path)
                if src.exists():
                    bdir = Path(settings.MODEL_DIR) / "backups"
                    bdir.mkdir(parents=True, exist_ok=True)
                    dst = bdir / f"rl_qtable_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
                    shutil.copyfile(src, dst)
                    log.info(f"[Backup] Q-table backed up: {dst}")
                    # notify via Telegram if configured
                    try:
                        from notifications.telegram import send_telegram
                        send_telegram(f"[Backup] Q-table backed up: {dst}")
                    except Exception:
                        pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning(f"[Backup] failed: {e}")

    async def _daily_replay_and_save(self):
        """Replay the journal daily to re-train / update RL Q-table."""
        # initial delay to avoid running immediately on startup
        await asyncio.sleep(30)
        while True:
            try:
                # Replay log to seed RL learning
                self.agent2.learn_from_logs(self.risk.journal_path)
                # Ensure Q-table persisted
                self.agent2.q.save(self.agent2.qtable_path)
                log.info("[DailyTrain] RL replayed journal and Q-table saved")
                # Sleep 24h
                await asyncio.sleep(24 * 3600)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning(f"[DailyTrain] error: {e}")
                await asyncio.sleep(60 * 10)

    async def _monitor_active_trades(self, current_price: float):
        """Soft take-profit / stop-loss enforcement: close trades early when
        target profit or max loss hit. Uses settings.TARGET_PROFIT_PER_TRADE_USD
        and settings.MAX_TRADE_LOSS_USD as soft thresholds.
        """
        still = []
        tgt = float(getattr(settings, 'TARGET_PROFIT_PER_TRADE_USD', 100.0))
        max_loss = float(getattr(settings, 'MAX_TRADE_LOSS_USD', 500.0))
        payout_frac = 0.82
        now = datetime.now()
        for t in self.active_trades:
            # compute an early-closure decision based on current price
            entry = t.get('entry_price')
            if entry is None:
                still.append(t); continue
            direction = t.get('signal')
            amount = float(t.get('amount', settings.TRADE_AMOUNT))
            # approximate PnL if we were to close now (binary payout model)
            potential_win = (direction == 'BUY' and current_price > entry) or (
                direction == 'SELL' and current_price < entry)
            potential_pnl = amount * payout_frac if potential_win else -amount

            # Early take-profit
            if potential_win and potential_pnl >= tgt:
                log.info(f"[TP] Early close {direction} entry={entry:.5f} now={current_price:.5f} PnL=${potential_pnl:+.2f}")
                self.risk.update_pnl_and_journal(t['timestamp'], 'WIN', potential_pnl)
                self.agent2.update_after_result('WIN', potential_pnl)
                self.supervisor.record_outcome(True)
                self._total += 1
                self._wins += 1
                continue

            # Early stop-loss
            if (not potential_win) and abs(potential_pnl) >= max_loss:
                log.info(f"[SL] Early close {direction} entry={entry:.5f} now={current_price:.5f} PnL=${potential_pnl:+.2f}")
                self.risk.update_pnl_and_journal(t['timestamp'], 'LOSS', potential_pnl)
                self.agent2.update_after_result('LOSS', potential_pnl)
                self.supervisor.record_outcome(False)
                self._total += 1
                continue

            # If duration expired, keep for resolution routine
            if (now - t["placed_at"]).total_seconds() >= t.get('duration', settings.FTT_DURATION):
                still.append(t)
            else:
                still.append(t)

        self.active_trades = still

    # ── Main loop ────────────────────────────────────────────────
    async def run(self):
        if not await self.setup():
            return
        self.running = True
        log.info(f"Polling every {self.TICK_INTERVAL}s | Decisions every {self.DECISION_INTERVAL}s")

        try:
            while self.running:
                t0 = time.monotonic()

                # Health check
                healthy, reason, recoverable = await self.supervisor.verify_pipeline_health()
                if not healthy:
                    if recoverable:
                        self.supervisor.handle_tick_outcome(False)
                        if self.supervisor.consecutive_failures >= self.supervisor.max_consecutive_failures:
                            if not await self.supervisor.recover_pipeline():
                                log.critical("Pipeline unrecoverable — shutting down.")
                                break
                        sleep_duration = 2
                    else:
                        log.warning(f"[Supervisor] Non-recoverable pause: {reason}")
                        sleep_duration = 30
                    await asyncio.sleep(sleep_duration)
                    continue

                # Periodic asset check
                if t0 - self._last_asset_check_ts >= self.ASSET_CHECK_EVERY:
                    self._last_asset_check_ts = t0
                    new = await self.supervisor.ensure_best_asset()
                    if new != self._current_asset:
                        log.info(f"Asset switch: {self._current_asset} → {new}")
                        self._current_asset = new
                        self.agent1.reset(new)
                        try:
                            from data.fetcher import fetch_candles
                            df = fetch_candles(new, "M1", n=30)
                            if not df.empty:
                                self.agent1.seed_from_dataframe(df)
                                log.info(f"[AssetSwitch] Re-seeded Agent1 for {new}")
                        except Exception as e:
                            log.warning(f"[AssetSwitch] Unable to re-seed {new}: {e}")

                # Price tick
                price = await self._get_price()
                self.agent1.add_tick(price)
                self.supervisor.handle_tick_outcome(True)

                # Soft TP/SL monitoring (may close some trades early)
                await self._monitor_active_trades(price)

                # Resolve completed trades
                await self._resolve_completed_trades(price)

                # Decision cycle
                if t0 - self._last_decision_ts >= self.DECISION_INTERVAL:
                    self._last_decision_ts = t0
                    await self._evaluate_and_trade(price)

                elapsed = time.monotonic() - t0
                await asyncio.sleep(max(0.05, self.TICK_INTERVAL - elapsed))

        except KeyboardInterrupt:
            log.info("Shutdown requested.")
        except Exception as e:
            log.critical(f"Fatal: {e}", exc_info=True)
        finally:
            await self._shutdown()

    # ── Decision engine ──────────────────────────────────────────
    async def _evaluate_and_trade(self, current_price: float):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        a1_signal, a1_confidence = self.agent1.analyze()
        log.info(f"[Agent1] {a1_signal.value} @ {a1_confidence:.2%}")

        # ✓ FIX: Allow signals even if not all 4 TFs agree (don't wait for HOLD forever)
        if a1_signal == Signal.HOLD:
            log.debug(f"[Agent1] HOLD (weak consensus) — checking if we can still trade...")
            # Try to get strongest directional signal from any TF
            tf_state  = self.agent1.get_latest_multi_tf_state()
            if not tf_state:
                log.info("[Agent1] HOLD — no TF data yet.")
                return
            # Count buy vs sell votes across TFs
            buy_votes = sum(1 for tf, data in tf_state.items() if data.get("vote") == "BUY")
            sell_votes = sum(1 for tf, data in tf_state.items() if data.get("vote") == "SELL")
            
            if buy_votes >= 2:
                a1_signal = Signal.BUY
                a1_confidence = sum(tf_state[tf]["confidence"] for tf in tf_state if tf_state[tf].get("vote") == "BUY") / max(buy_votes, 1)
                log.info(f"[Agent1] Overriding HOLD → BUY (from {buy_votes} TFs) @ {a1_confidence:.2%}")
            elif sell_votes >= 2:
                a1_signal = Signal.SELL
                a1_confidence = sum(tf_state[tf]["confidence"] for tf in tf_state if tf_state[tf].get("vote") == "SELL") / max(sell_votes, 1)
                log.info(f"[Agent1] Overriding HOLD → SELL (from {sell_votes} TFs) @ {a1_confidence:.2%}")
            else:
                log.info("[Agent1] HOLD — insufficient TF agreement.")
                return

        tf_state  = self.agent1.get_latest_multi_tf_state()
        state_key = self.agent2.get_state_key(tf_state)

        # Get RL recommendation for logging/training only; do not let it change live decisions when disabled.
        rl_action = None
        rl_confidence = 0.0
        rl_signal = None
        rl_visits = 0
        rl_experienced = False
        if settings.RL_USE_IN_LIVE_TRADING:
            rl_action, rl_confidence = self.agent2.get_recommendation(state_key)
            rl_signal = Signal.BUY if rl_action == 0 else Signal.SELL
            rl_visits = sum(self.agent2.q.visits.get(state_key, [0, 0]))
            rl_experienced = rl_visits >= 10
            log.info(f"[Agent2] {rl_signal.value} @ {rl_confidence:.2%} | "
                     f"state={state_key} | visits={rl_visits}")
        else:
            log.info(f"[Agent2] Observer mode | state={state_key}")

        final_signal = a1_signal
        
        # ✓ FIX: Calculate state consensus (how aligned are the votes?)
        consensus = self._calculate_consensus_score(tf_state, final_signal.value)
        log.info(f"[StateQuality] Consensus ratio={consensus:.1%} (votes aligned for {final_signal.value})")
        
        # ✓ FIX: Reject trades with low consensus (<50%)
        if consensus < 0.50:
            log.warning(f"[StateFilter] Consensus {consensus:.1%} < 50% threshold → SKIP")
            return
        
        if settings.RL_USE_IN_LIVE_TRADING:
            final_conf = self._combine_confidences(a1_confidence, rl_confidence, rl_experienced, consensus)
        else:
            final_conf = a1_confidence
        chart_strength = self.agent1.evaluate_chart_strength()
        if chart_strength != 0.0:
            final_conf = min(0.99, max(0.35, final_conf + chart_strength * 0.04))
        log.info(f"[Fusion] ✓ CONSENSUS {final_signal.value} @ {final_conf:.2%} | chart_strength={chart_strength:.3f}")

        if (final_signal == Signal.BUY and chart_strength < -0.10) or \
           (final_signal == Signal.SELL and chart_strength > 0.10):
            log.info("[Chart] Asset chart pattern conflicts with signal — skip")
            return

        # ── Regime Detection & Strategy Validation ───────────────────
        b1m = self.agent1.builders.get(60)
        if b1m and len(b1m) >= 20:
            closes = b1m.get_closes()
            highs = b1m.get_highs()
            lows = b1m.get_lows()

            # Get 1m candle indicators
            from agents.agent_multi_timeframe import _rsi, _macd, _bollinger
            rsi = _rsi(closes, 14)
            macd_val, macd_signal = _macd(closes)
            bb_up, bb_mid, bb_lo = _bollinger(closes, 20)

            # Estimate ATR
            atr = np.mean([h - l for h, l in zip(highs[-14:], lows[-14:])])

            # Detect regime
            regime = self.regime.detect_regime(closes, highs, lows, rsi, macd_val, macd_signal, bb_up, bb_mid, bb_lo, atr)
            log.info(f"[Regime] {regime} | RSI={rsi:.1f} | MACD={macd_val:.6f} | Volatility")

            # Validate signal against regime
            is_valid, regime_reason = self.regime.validate_signal(final_signal.value, regime)
            log.info(f"[RegimeValidation] {regime_reason}")
            if not is_valid:
                log.info(f"[RegimeGate] Signal rejected by regime rules — skip")
                return

            # Analyze previous candles (5s to 1m) for confirmation
            prev_candles_5s = self.agent1.builders.get(5)
            prev_candles_1m = self.agent1.builders.get(60)
            if prev_candles_5s and len(prev_candles_5s) >= 5:
                closes_5s = prev_candles_5s.get_closes()
                highs_5s = prev_candles_5s.get_highs()
                lows_5s = prev_candles_5s.get_lows()
                pattern_scores = self.regime.analyze_previous_candles(closes_5s, highs_5s, lows_5s, lookback=5)
                
                uptrend_strength = pattern_scores.get('uptrend_strength', 0.0)
                downtrend_strength = pattern_scores.get('downtrend_strength', 0.0)
                momentum = pattern_scores.get('momentum', 0.0)

                log.info(f"[PrevCandles] uptrend={uptrend_strength:.2f} downtrend={downtrend_strength:.2f} momentum={momentum:.6f}")

                # Confirm signal with pattern
                if final_signal == Signal.BUY and uptrend_strength > 0.4 and momentum > 0:
                    final_conf = min(0.99, final_conf + 0.05)
                    log.info(f"[PrevCandles] BUY confirmed by uptrend pattern → +5% conf")
                elif final_signal == Signal.SELL and downtrend_strength > 0.4 and momentum < 0:
                    final_conf = min(0.99, final_conf + 0.05)
                    log.info(f"[PrevCandles] SELL confirmed by downtrend pattern → +5% conf")
                elif final_signal == Signal.BUY and downtrend_strength > 0.5:
                    final_conf = max(0.35, final_conf - 0.08)
                    log.info(f"[PrevCandles] BUY weakened by downtrend pattern → -8% conf")
                elif final_signal == Signal.SELL and uptrend_strength > 0.5:
                    final_conf = max(0.35, final_conf - 0.08)
                    log.info(f"[PrevCandles] SELL weakened by uptrend pattern → -8% conf")

        # ✓ FIX: MUCH lower confidence gate for startup (was 0.55)
        min_confidence = max(settings.CONFIDENCE_THRESHOLD, 0.40)  # Lower floor for startup
        if final_conf < min_confidence:
            log.info(f"[Gate] {final_conf:.2%} < {min_confidence:.2%} — skip")
            return

        # Execute
        mode    = "ftt" if settings.TRADE_MODE in ("ftt", "both") else settings.TRADE_MODE
        success = await self.supervisor.safe_execute_trade(final_signal, final_conf, mode)
        log.info(f"[Supervisor] Trade placed={success}")

        record = TradeRecord(
            timestamp  = ts,
            asset      = self._current_asset,
            mode       = mode,
            signal     = final_signal.value,
            confidence = final_conf,
            amount     = settings.TRADE_AMOUNT,
            result     = "PENDING" if success else "FAILED",
            pnl        = 0.0,
            state_key  = state_key,
        )
        self.risk.record_trade(record)

        if success and mode == "ftt":
            # Register RL state/action only for training; the live trade itself is based on Agent1.
            if rl_action is None:
                rl_action = 0 if final_signal == Signal.BUY else 1
            self.agent2.register_trade(state_key, rl_action)
            self.active_trades.append({
                "timestamp":   ts,
                "placed_at":   datetime.now(),
                "entry_price": current_price,
                "signal":      final_signal.value,
                "amount":      settings.TRADE_AMOUNT,
                "duration":    settings.FTT_DURATION,
                "state_key":   state_key,
                "action":      rl_action,
            })
            log.info(f"FTT tracked | entry={current_price:.5f} | {final_signal.value}")

    def _calculate_quality_penalty(self, state_key: str) -> float:
        """
        Returns a quality penalty (0.0-1.0) based on state consensus.
        Used to dampen RL learning for weak-consensus states.
        
        ✓ NEW: Prevents Q-table corruption from lucky wins in poor states
        """
        if not state_key:
            return 1.0
        
        # Parse state_key format: "5NL|15NL|30NL|60BH"
        parts = state_key.split("|")
        if not parts or len(parts) < 2:
            return 1.0
        
        # Count total votes and check diversity
        total_parts = len(parts)
        
        # Count B, S, N votes
        b_count = sum(1 for v in parts if "B" in v)
        s_count = sum(1 for v in parts if "S" in v)
        n_count = sum(1 for v in parts if "N" in v)
        
        max_vote_count = max(b_count, s_count, n_count)
        consensus_ratio = max_vote_count / total_parts if total_parts > 0 else 1.0
        
        # Map consensus to penalty:
        # 100% (4/4): penalty=1.0 (no reduction)
        # 75% (3/4):  penalty=0.9 (10% reduction)
        # 50% (2/4):  penalty=0.7 (30% reduction)
        # 25% (1/4):  penalty=0.4 (60% reduction)
        if consensus_ratio >= 0.75:
            return 1.0
        elif consensus_ratio >= 0.50:
            return 0.85
        elif consensus_ratio >= 0.25:
            return 0.60
        else:
            return 0.40

    # ── Outcome resolution ───────────────────────────────────────
    async def _resolve_completed_trades(self, price: float):
        now, still = datetime.now(), []
        for t in self.active_trades:
            if (now - t["placed_at"]).total_seconds() < t["duration"]:
                still.append(t); continue
            exit_p = price or t["entry_price"]
            win = ((t["signal"] == "BUY"  and exit_p > t["entry_price"]) or
                   (t["signal"] == "SELL" and exit_p < t["entry_price"]))
            result = "WIN" if win else "LOSS"
            pnl    = t["amount"] * 0.82 if win else -t["amount"]
            log.info(f"🏆 {t['signal']} {t['entry_price']:.5f}→{exit_p:.5f} "
                     f"{result} PnL=${pnl:+.2f}")
            self.risk.update_pnl_and_journal(t["timestamp"], result, pnl)
            
            # ✓ FIX: Calculate quality penalty and pass to RL update
            quality_penalty = self._calculate_quality_penalty(t.get("state_key", ""))
            self.agent2.update_after_result(result, pnl, quality_penalty)
            
            if quality_penalty < 1.0:
                log.info(f"[RL-Update] state_key={t.get('state_key')} result={result} "
                        f"quality_penalty={quality_penalty:.2f}")
            
            # Update asset performance history for selector agent
            if hasattr(self, 'asset_selector'):
                self.asset_selector.update_trade_history(t.get('asset', self._current_asset), result)
            
            self.supervisor.record_outcome(win)
            self._total += 1
            if win: self._wins += 1
            wr = self._wins / self._total
            log.info(f"Session: {self._wins}/{self._total} wins | win-rate={wr:.0%}")
        self.active_trades = still

    # ── Shutdown ─────────────────────────────────────────────────
    async def _shutdown(self):
        self.running = False
        await self.bot.stop()
        # cancel background tasks
        for t in list(self._bg_tasks):
            try:
                t.cancel()
            except Exception:
                pass
        s  = self.risk.status()
        wr = self._wins / self._total if self._total else 0
        log.info("═" * 70)
        log.info(f"  Trades={self._total} | Wins={self._wins} | Win-rate={wr:.0%}")
        log.info(f"  Daily P&L=${s['daily_pnl']:+.2f}")
        log.info("═" * 70)


if __name__ == "__main__":
    try:
        asyncio.run(MultiAgentTradingSystem().run())
    except KeyboardInterrupt:
        pass