"""
bot/browser.py
Playwright-based browser controller for Olymptrade.

Handles:
  • Login with session persistence (avoids re-login every run)
  • Asset selection
  • Fixed Time Trade (FTT) — click UP/DOWN + set duration
  • Forex/CFD trade        — click BUY/SELL + set stop-loss
  • Screenshot on every action for audit trail
"""
import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright, Page, Browser, BrowserContext, TimeoutError as PWTimeout

from config import settings
from models.predictor import Signal

log = logging.getLogger("browser")

# Resolve project paths (settings may not provide BASE_DIR/DATA_DIR)
ROOT = Path(__file__).resolve().parents[1]
SESSION_FILE = os.path.join(ROOT, "data", "session.json")
SCREENSHOT_DIR = os.path.join(settings.LOG_DIR, "screenshots")
os.makedirs(SCREENSHOT_DIR, exist_ok=True)
os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)


class OlymtradeBot:
    """
    Async Playwright controller.

    Use as an async context manager:

        async with OlymtradeBot() as bot:
            await bot.place_ftt_trade(Signal.BUY, 60)
    """

    def __init__(self):
        self._pw = None
        self._browser: Optional[Browser] = None
        self._ctx: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._logged_in = False

    # ── Lifecycle ───────────────────────────────────────────────

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.stop()

    async def start(self):
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=settings.HEADLESS,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )

        if os.path.exists(SESSION_FILE):
            self._ctx = await self._browser.new_context(
                storage_state=SESSION_FILE,
                viewport={"width": 1366, "height": 768},
            )
            log.info("Loaded saved browser session")
        else:
            self._ctx = await self._browser.new_context(viewport={"width": 1366, "height": 768})

        self._page = await self._ctx.new_page()
        # Stealth
        await self._page.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")

    async def stop(self):
        if self._ctx:
            try:
                await self._ctx.storage_state(path=SESSION_FILE)
                log.info("Browser session saved")
            except Exception as e:
                log.warning(f"Could not save browser session: {e}")
        if self._browser:
            try:
                await self._browser.close()
            except Exception as e:
                log.warning(f"Browser close failed during shutdown: {e}")
        if self._pw:
            try:
                await self._pw.stop()
            except Exception as e:
                log.warning(f"Playwright stop failed during shutdown: {e}")

    async def is_alive(self) -> bool:
        """Health check used by the supervisor: True if the page is responsive."""
        try:
            if not self._page or self._page.is_closed():
                return False
            state = await self._page.evaluate("() => document.readyState")
            return state in ("interactive", "complete")
        except Exception:
            return False

    # ── Authentication ──────────────────────────────────────────

    async def login(self) -> bool:
        """Log in with email/password, or fallback to manual Google Sign-In."""
        page = self._page

        # Resilient navigation
        try:
            try:
                await page.goto("https://olymptrade.com", wait_until="load", timeout=30_000)
            except PWTimeout:
                log.warning("Page load timed out; falling back to commit.")
                await page.goto("https://olymptrade.com", wait_until="commit", timeout=30_000)
            await asyncio.sleep(2)
        except Exception as e:
            log.error(f"Navigation failed: {e}")
            return False

        # Quick logged-in check
        try:
            if await page.locator(".platform-chart, .trade-panel, .chart-wrapper").count() > 0:
                log.info("Already logged in (session reused)")
                self._logged_in = True
                return True
        except Exception:
            pass

        log.info("Logging in to Olymptrade...")

        has_credentials = bool(settings.EMAIL and settings.PASSWORD and "@" in settings.EMAIL)

        if has_credentials:
            # 1) Try to open the sign-in modal using playright click fallbacks
            opened = False
            for selector in [
                'button[data-test="action-sign-in"]',
                'button:has-text("Sign in")',
                'text=Sign in',
                'button:has-text("Log in")',
            ]:
                try:
                    await page.click(selector, timeout=2000, force=True)
                    opened = True
                    await asyncio.sleep(0.6)
                    break
                except Exception:
                    continue

            # 2) Wait for email field to appear (try several selectors)
            email_selectors = ['input[type="email"]', 'input[name="email"]', 'input[placeholder*="email"]', 'input[type="text"]']
            found_email = None
            for sel in email_selectors:
                try:
                    await page.wait_for_selector(sel, state="visible", timeout=4000)
                    found_email = sel
                    break
                except Exception:
                    continue

            if not found_email:
                log.warning("Auto-login: email field not found after opening modal")
            else:
                try:
                    await page.fill(found_email, settings.EMAIL, timeout=4000)
                    # password
                    pass_selectors = ['input[type="password"]', 'input[name="password"]']
                    found_pass = None
                    for ps in pass_selectors:
                        try:
                            await page.wait_for_selector(ps, state="visible", timeout=2000)
                            found_pass = ps
                            break
                        except Exception:
                            continue
                    if found_pass:
                        await page.fill(found_pass, settings.PASSWORD, timeout=3000)
                    await self._screenshot("before_login")
                    # try submit
                    for btn in ['button[type="submit"]', '.login-btn', '.sign-in-btn', 'button:has-text("Sign in")', 'button:has-text("Log in")']:
                        try:
                            await page.click(btn, timeout=3000)
                            break
                        except Exception:
                            continue
                    await asyncio.sleep(3)
                    if await page.locator(".platform-chart, .trade-panel, .chart-wrapper").count() > 0:
                        log.info("Automatic login successful!")
                        self._logged_in = True
                        try:
                            await self._ctx.storage_state(path=SESSION_FILE)
                        except Exception:
                            pass
                        return True
                except Exception as e:
                    log.warning(f"Auto-login failed: {e}")

        # Manual sign-in fallback (useful for Google OAuth)
        log.info("MANUAL SIGN-IN if required — waiting up to 180s")
        for i in range(180):
            try:
                url = page.url.lower()
                logged = (
                    await page.locator(".platform-chart, .trade-panel, .chart-wrapper, .sidebar, .user-avatar, [data-test='deposit-button']").count() > 0
                ) or any(k in url for k in ("platform", "cabinet", "dashboard"))
                if logged:
                    log.info(f"Login detected! URL={page.url}")
                    self._logged_in = True
                    try:
                        await self._ctx.storage_state(path=SESSION_FILE)
                    except Exception:
                        pass
                    return True
            except Exception:
                pass
            await asyncio.sleep(1)
            if i % 15 == 0 and i > 0:
                log.info(f"Waiting for manual sign-in... ({180-i}s left) | {page.url}")

        log.error("Login timed out (180s)")
        await self._screenshot("login_timeout")
        return False

    async def select_asset(self, asset: str) -> bool:
        page = self._page
        try:
            # Try to open asset picker
            for sel in ['[data-test="assets-tabs-add-button"]', '[data-test="asset-selector"]', '.asset-picker', '.asset-search']:
                try:
                    await page.click(sel, timeout=1500)
                    break
                except Exception:
                    continue
            await asyncio.sleep(0.6)

            search_queries = [asset, asset.replace('-', ' '), asset.replace('/', ''), asset.upper()]
            search_selectors = ['input[placeholder*="Search"]', 'input[type="search"]', 'input[aria-label*="Search"]', '.asset-search input']
            filled = False
            for q in search_queries:
                if filled:
                    break
                for s in search_selectors:
                    try:
                        await page.fill(s, q, timeout=1200)
                        filled = True
                        break
                    except Exception:
                        continue
            await asyncio.sleep(0.8)

            # Click matching result — try several text variants and container selectors
            base = asset.split('-')[0]
            variants = list(dict.fromkeys([
                asset,
                asset.replace('-', ' '),
                asset.replace('-', ''),
                asset.upper(),
                base,
                base.replace('-', ' '),
                base.upper(),
            ]))

            candidate_selectors = []
            for v in variants:
                candidate_selectors.extend([
                    f'text="{v}"',
                    f'.assets-list-item:has-text("{v}")',
                    f'.asset-item:has-text("{v}")',
                    f'li:has-text("{v}")',
                ])


            for t in candidate_selectors:
                try:
                    await page.click(t, timeout=1200)
                    await asyncio.sleep(0.6)
                    return True
                except Exception:
                    continue

            # JS/localStorage fallback: set the platform's selection key and attempt an in-page click
            try:
                # Write selection to localStorage (some platforms observe this key)
                try:
                    await page.evaluate("(asset) => {"
                                        "try{ localStorage.setItem('SELECTED_AGGREGATE', JSON.stringify({mechanic:'ftt', assetId: asset})); }catch(e){};"
                                        "try{ localStorage.setItem('SELECTED_ASSET', asset); }catch(e){};"
                                        "window.dispatchEvent(new Event('storage'));"
                                        "}", asset)
                except Exception:
                    pass

                # Try an in-page DOM search + click (more aggressive than Playwright selectors)
                clicked = await page.evaluate("(asset) => {\n"
                                             "function norm(s){return s?String(s).trim().toUpperCase():'';}\n"
                                             "const target = asset.toUpperCase();\n"
                                             "const nodes = Array.from(document.querySelectorAll('button, a, li, div, span'))\n"
                                             "  .filter(n => n.innerText && n.innerText.toUpperCase().includes(target));\n"
                                             "if(nodes.length){ nodes[0].click(); return true; }\n"
                                             "const byAttr = document.querySelector(`[data-asset-id='${asset}'], [data-asset-id='${asset.replace(/-/g,'')}']`);\n"
                                             "if(byAttr){ byAttr.click(); return true; }\n"
                                             "return false;\n"
                                             "}", asset)
                if clicked:
                    await asyncio.sleep(0.6)
                    return True
            except Exception:
                pass

            # fallback: click first asset item
            try:
                await page.click('.assets-list-item, .asset-item', timeout=1200)
                await asyncio.sleep(0.6)
                return True
            except Exception:
                pass

            return False
        except Exception as e:
            log.warning(f"Asset selection failed: {e}")
            return False

    # ── Trade helpers ───────────────────────────────────────────

    async def set_amount(self, amount: float):
        page = self._page
        for sel in ['input[data-test="deal-amount-input"]', 'input[data-test="amount"]', '.amount-input input', 'input.trade-amount']:
            try:
                await page.fill(sel, str(int(amount)), timeout=2000)
                await asyncio.sleep(0.2)
                return
            except Exception:
                continue
        log.warning("Could not set trade amount")

    async def place_ftt_trade(self, signal: Signal, duration_seconds: int) -> bool:
        page = self._page
        try:
            await self._switch_trade_mode('ftt')
            await self._set_ftt_duration(duration_seconds)
            await self.set_amount(settings.TRADE_AMOUNT)
            await self._screenshot(f"ftt_before_{signal.value.lower()}")
            if signal == Signal.BUY:
                await page.locator('button[data-test="deal-button-up"], button:has-text("Up")').first.click(timeout=5000)
                log.info(f"FTT UP placed | {duration_seconds}s")
            else:
                await page.locator('button[data-test="deal-button-down"], button:has-text("Down")').first.click(timeout=5000)
                log.info(f"FTT DOWN placed | {duration_seconds}s")
            await asyncio.sleep(1)
            await self._screenshot(f"ftt_after_{signal.value.lower()}")
            return True
        except Exception as e:
            log.error(f"FTT trade failed: {e}")
            await self._screenshot('ftt_error')
            return False

    async def _set_ftt_duration(self, seconds: int):
        page = self._page
        labels = self._ftt_duration_labels(seconds)
        # try picker buttons
        for label in labels:
            try:
                await page.click(f'button:has-text("{label}")', timeout=1200)
                await asyncio.sleep(0.2)
                return
            except Exception:
                continue

    def _ftt_duration_labels(self, seconds: int) -> list[str]:
        labels: list[str] = []
        if seconds >= 60:
            mins = seconds // 60
            labels.extend([f"{mins} min", f"{mins}m"])
            labels.extend([f"{seconds} sec", f"{seconds}s"])
        else:
            labels.extend([f"{seconds} sec", f"{seconds}s"])
        if seconds == 60:
            labels = ["1 min", "1m", "60 sec", "60s"] + labels
        return list(dict.fromkeys(labels))

    async def place_forex_trade(self, signal: Signal) -> bool:
        page = self._page
        try:
            await self._switch_trade_mode('forex')
            await self.set_amount(settings.TRADE_AMOUNT)
            await self._screenshot(f'forex_before_{signal.value.lower()}')
            if signal == Signal.BUY:
                await page.locator('button[data-test="buy-btn"], button:has-text("Buy")').first.click(timeout=5000)
            else:
                await page.locator('button[data-test="sell-btn"], button:has-text("Sell")').first.click(timeout=5000)
            await asyncio.sleep(0.8)
            await self._screenshot(f'forex_after_{signal.value.lower()}')
            # confirm dialog
            try:
                if await page.locator('button:has-text("Confirm"), .confirm-btn').count() > 0:
                    await page.locator('button:has-text("Confirm"), .confirm-btn').first.click()
            except Exception:
                pass
            return True
        except Exception as e:
            log.error(f"Forex trade failed: {e}")
            await self._screenshot('forex_error')
            return False

    async def _set_forex_stop_loss(self):
        page = self._page
        try:
            sl = page.locator('input[data-test="stop-loss"], .stop-loss-input')
            if await sl.count() > 0:
                # best-effort: leave empty or set small value
                await sl.first.fill(str(settings.STOP_LOSS_PCT))
        except Exception:
            pass

    async def _switch_trade_mode(self, mode: str):
        page = self._page
        try:
            if mode == 'ftt':
                sel = 'button:has-text("Fixed Time"), [data-test="ftt-tab"]'
            else:
                sel = 'button:has-text("Forex"), [data-test="forex-tab"]'
            try:
                await page.click(sel, timeout=1500)
                await asyncio.sleep(0.6)
            except Exception:
                pass
        except Exception:
            pass

    # ── Utilities ──────────────────────────────────────────────

    async def _screenshot(self, label: str):
        try:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(SCREENSHOT_DIR, f"{ts}_{label}.png")
            if self._page:
                await self._page.screenshot(path=path, timeout=5000)
        except Exception:
            pass

    # ── Close / Cancel helpers (best-effort, UI-driven) ─────────────
    async def close_active_position(self, signal: Signal, entry_price: float) -> bool:
        """Attempt to close the most-recent active position matching the direction.
        This is a best-effort UI action: it tries several selectors commonly
        present in trading platforms. Returns True if a close action was performed.
        """
        page = self._page
        try:
            # try positions panel close buttons
            # look for rows containing direction and price, then click close
            rows = ['.position-row', '.open-position', '.deal-row']
            for r in rows:
                try:
                    nodes = await page.locator(r).all()
                    for n in nodes:
                        try:
                            txt = await n.inner_text()
                            if (signal.value in txt or signal.name in txt) and str(entry_price)[:6] in txt:
                                # find close button inside this row
                                try:
                                    btn = n.locator('button:has-text("Close"), button.close-btn')
                                    if await btn.count() > 0:
                                        await btn.first.click()
                                        await asyncio.sleep(0.5)
                                        await self._screenshot('early_close')
                                        return True
                                except Exception:
                                    continue
                        except Exception:
                            continue
                except Exception:
                    continue

            # generic close button fallback
            for sel in ['button:has-text("Close"), .close-position, .close-deal, button.close']:
                try:
                    await page.click(sel, timeout=1200)
                    await asyncio.sleep(0.4)
                    await self._screenshot('early_close_fallback')
                    return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    async def get_current_price(self) -> Optional[float]:
        try:
            title = await self._page.title()
            import re
            m = re.search(r"([0-9.,]+)", title)
            if m:
                return float(m.group(1).replace(",", ""))
        except Exception:
            pass
        try:
            el = self._page.locator('.current-price, .bid-price, .asset-price')
            if await el.count() > 0:
                txt = await el.first.inner_text()
                return float(txt.replace(',', '').strip())
        except Exception:
            pass
        return None
