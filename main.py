#!/usr/bin/env python3
"""
DAChain Inception Testnet Farm — 30 wallets
Chain ID: 21894  |  RPC: https://rpctest.dachain.tech
Explorer: https://exptest.dachain.tech
"""
import os, sys, json, time, random, logging
from datetime import datetime, date
from web3 import Web3
from eth_account import Account
from playwright.sync_api import sync_playwright

sys.stdout.reconfigure(line_buffering=True)

# ── Logging ─────────────────────────────────────────────────────────────────
os.makedirs(os.path.expanduser("~/dachain-farm"), exist_ok=True)
LOG_FILE = os.path.expanduser("~/dachain-farm/farm.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
)
log = logging.getLogger()

# ── Config ───────────────────────────────────────────────────────────────────
RPC      = "https://rpctest.dachain.tech"
CHAIN_ID = 21894
EXPLORER = "https://exptest.dachain.tech/tx"
FAUCET   = "https://faucet.dachain.tech"

import sys as _sys; _sys.path.insert(0, '/root/bin')
from proxy_utils import load_proxies, find_working_proxy
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))
PROXIES = load_proxies()

_raw_keys = os.getenv("DACHAIN_PRIVATE_KEYS", "")
PRIVATE_KEYS = [k.strip() for k in _raw_keys.split(",") if k.strip()]
if not PRIVATE_KEYS:
    log.error("DACHAIN_PRIVATE_KEYS not set in .env")
    sys.exit(1)

# Minimal ERC-20 storage contract — used for deploy activity
DUMMY_BYTECODE = (
    "0x608060405234801561001057600080fd5b5060c0806100206000396000f3fe"
    "6080604052348015600f57600080fd5b506004361060285760003560e01c8063"
    "2e64cec114602d5780636057361d14603f575b600080fd5b60005460405190"
    "815260200160405180910390f35b604e60596004803603810190604a919060"
    "9c565b605b565b005b8060008190555050565b60008135905060968160b2565b"
    "92915050565b60006020828403121560ad5760ac60ad565b5b600060b984828"
    "50160876090565b91505092915050565b60bb8160c1565b811460c557600080"
    "fd5b50565b600081905091905056fe"
).replace(" ", "")

# Faucet claim state: tracks last claim date per wallet
CLAIM_STATE_FILE = os.path.expanduser("~/dachain-farm/claim_state.json")


# ── Claim state helpers ──────────────────────────────────────────────────────
def load_claim_state() -> dict:
    if os.path.exists(CLAIM_STATE_FILE):
        with open(CLAIM_STATE_FILE) as f:
            return json.load(f)
    return {}

def save_claim_state(state: dict):
    with open(CLAIM_STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def faucet_claimed_today(address: str) -> bool:
    state = load_claim_state()
    last = state.get(address.lower())
    return last == str(date.today())

def mark_faucet_claimed(address: str):
    state = load_claim_state()
    state[address.lower()] = str(date.today())
    save_claim_state(state)


# ── Web3 helpers ─────────────────────────────────────────────────────────────
def make_w3(proxy_url: str | None = None) -> Web3:
    kwargs = {"timeout": 30}
    if proxy_url:
        kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
    return Web3(Web3.HTTPProvider(RPC, request_kwargs=kwargs))

def get_balance(w3: Web3, address: str) -> float:
    return float(w3.from_wei(w3.eth.get_balance(address), "ether"))

def get_tx_base(w3: Web3, sender: str, value: int = 0, gas: int = 300_000) -> dict:
    nonce = w3.eth.get_transaction_count(sender)
    try:
        block = w3.eth.get_block("latest")
        base  = block.get("baseFeePerGas")
        if base:
            return {
                "from": sender, "nonce": nonce, "chainId": CHAIN_ID,
                "value": value, "gas": gas,
                "maxFeePerGas": int(base * 1.5) + w3.to_wei(0.001, "gwei"),
                "maxPriorityFeePerGas": w3.to_wei(random.uniform(0.001, 0.005), "gwei"),
            }
    except Exception:
        pass
    return {
        "from": sender, "nonce": nonce, "chainId": CHAIN_ID,
        "value": value, "gas": gas,
        "gasPrice": int(w3.eth.gas_price * 1.3),
    }

def send_tx(w3: Web3, acc, tx: dict, tag: str, retries: int = 3) -> bool:
    for attempt in range(1, retries + 1):
        try:
            signed   = acc.sign_transaction(tx)
            tx_hash  = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt  = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
            ok = receipt.status == 1
            log.info(f"{tag} {'✅' if ok else '❌'} {EXPLORER}/{tx_hash.hex()}")
            return ok
        except Exception as e:
            err = str(e)
            if attempt < retries and ("nonce" in err.lower() or "underpriced" in err.lower()):
                tx["nonce"] = w3.eth.get_transaction_count(acc.address)
                time.sleep(8)
                continue
            log.warning(f"{tag} ❌ {err[:100]}")
            return False

def pause(a: int = 30, b: int = 90):
    time.sleep(random.randint(a, b))


# ── Faucet via Playwright ─────────────────────────────────────────────────────
def claim_faucet(address: str, proxy_url: str | None = None, timeout: int = 90) -> bool:
    if faucet_claimed_today(address):
        log.info(f"  Faucet already claimed today for {address[:12]}")
        return True

    log.info(f"  Faucet → {address[:12]}... (proxy={'yes' if proxy_url else 'no'})")
    try:
        with sync_playwright() as p:
            launch_args = [
                "--no-sandbox", "--disable-setuid-sandbox",
                "--disable-dev-shm-usage", "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
            ]
            ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0.0.0 Safari/537.36")
            if proxy_url:
                from urllib.parse import urlparse
                parsed = urlparse(proxy_url)
                proxy_cfg = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
                if parsed.username:
                    proxy_cfg["username"] = parsed.username
                    proxy_cfg["password"] = parsed.password or ""
                browser = p.chromium.launch(
                    headless=True, args=launch_args,
                    proxy=proxy_cfg,
                )
            else:
                browser = p.chromium.launch(headless=True, args=launch_args)

            ctx  = browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=ua,
            )
            page = ctx.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            result = {"ok": False, "msg": "timeout"}

            def on_resp(resp):
                if "dispense" in resp.url:
                    try:
                        data = resp.json()
                        msg  = data.get("message", "")
                        result["msg"] = msg
                        result["ok"]  = bool(msg) and "error" not in msg.lower() \
                                        and "limit" not in msg.lower() \
                                        and "invalid" not in msg.lower()
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto(FAUCET, timeout=30000)
            page.wait_for_load_state("networkidle")
            time.sleep(5)

            page.locator("input[type='text']").fill(address)
            time.sleep(1)

            # Scroll cap-widget into viewport center and trigger with real mouse click
            page.evaluate(
                "document.querySelector('cap-widget')"
                ".scrollIntoView({block:'center',behavior:'instant'})"
            )
            time.sleep(1)
            page.mouse.click(640, 450)
            log.info("  Cap widget clicked — waiting for PoW (~30s)...")

            # cap state lives in shadow DOM
            JS_STATE = (
                "() => document.querySelector('cap-widget')"
                "?.shadowRoot?.querySelector('[data-state]')"
                "?.getAttribute('data-state')"
            )

            deadline = time.time() + timeout
            request_clicked = False
            while time.time() < deadline:
                if not request_clicked:
                    cap_state = page.evaluate(JS_STATE)
                    elapsed = int(time.time() - (deadline - timeout))
                    if elapsed % 10 < 2:
                        log.info(f"  cap state={cap_state} t+{elapsed}s")
                    if cap_state == "done":
                        log.info("  Cap solved!")
                        try:
                            page.locator("button:has-text('REQUEST')") \
                                .first.scroll_into_view_if_needed()
                            time.sleep(0.5)
                            page.locator("button:has-text('REQUEST')").first.click()
                            request_clicked = True
                            log.info("  REQUEST clicked")
                        except Exception as btn_e:
                            log.warning(f"  REQUEST click failed: {btn_e}")
                            request_clicked = True
                if result["msg"] != "timeout":
                    break
                time.sleep(2)

            browser.close()

        if result["ok"]:
            mark_faucet_claimed(address)
            log.info(f"  ✅ Faucet OK: {result['msg']}")
        else:
            log.warning(f"  ⚠️  Faucet: {result['msg']}")
        return result["ok"]

    except Exception as e:
        log.error(f"  Faucet error: {e}")
        return False


# ── On-chain actions ─────────────────────────────────────────────────────────
def act_self_transfer(w3, acc, tag):
    bal = get_balance(w3, acc.address)
    if bal < 0.05:
        log.info(f"{tag} self-transfer: low balance ({bal:.4f}), skip")
        return
    amt = w3.to_wei(random.uniform(0.01, min(0.1, bal * 0.3)), "ether")
    tx  = {**get_tx_base(w3, acc.address, value=amt, gas=21_000), "to": acc.address}
    log.info(f"{tag} 📤 Self-transfer {w3.from_wei(amt,'ether'):.4f} DACC")
    send_tx(w3, acc, tx, tag)

def act_multi_self(w3, acc, tag):
    """Burst of 3–5 self-transfers (builds tx count fast)."""
    bal = get_balance(w3, acc.address)
    if bal < 0.1:
        log.info(f"{tag} multi-self: low balance, skip")
        return
    count = random.randint(3, 5)
    for i in range(count):
        bal = get_balance(w3, acc.address)
        amt = w3.to_wei(random.uniform(0.005, 0.02), "ether")
        if amt > w3.to_wei(bal * 0.5, "ether"):
            break
        tx = {**get_tx_base(w3, acc.address, value=amt, gas=21_000), "to": acc.address}
        log.info(f"{tag} ⚡ Burst [{i+1}/{count}]")
        send_tx(w3, acc, tx, tag)
        time.sleep(random.randint(5, 15))

def act_deploy_contract(w3, acc, tag):
    log.info(f"{tag} 🚀 Deploy contract")
    tx = {**get_tx_base(w3, acc.address, gas=200_000), "data": DUMMY_BYTECODE}
    send_tx(w3, acc, tx, tag)

def act_deploy_then_transfer(w3, acc, tag):
    log.info(f"{tag} 🚀 Deploy + transfer")
    tx = {**get_tx_base(w3, acc.address, gas=200_000), "data": DUMMY_BYTECODE}
    ok = send_tx(w3, acc, tx, tag)
    if ok:
        pause(20, 60)
        act_self_transfer(w3, acc, tag, all_addrs)

def act_incremental(w3, acc, tag):
    """3 transfers with increasing amounts — natural pattern."""
    bal = get_balance(w3, acc.address)
    if bal < 0.1:
        log.info(f"{tag} incremental: low balance, skip")
        return
    for base in [0.005, 0.015, 0.04]:
        amt = w3.to_wei(base + random.uniform(0, base * 0.4), "ether")
        if float(w3.from_wei(amt, "ether")) > bal * 0.4:
            continue
        tx = {**get_tx_base(w3, acc.address, value=amt, gas=21_000), "to": acc.address}
        log.info(f"{tag} 📈 Incremental {w3.from_wei(amt,'ether'):.4f} DACC")
        send_tx(w3, acc, tx, tag)
        pause(40, 120)

def act_multi_deploy(w3, acc, tag):
    count = random.randint(2, 3)
    for i in range(count):
        log.info(f"{tag} 🚀 Multi-deploy [{i+1}/{count}]")
        tx = {**get_tx_base(w3, acc.address, gas=200_000), "data": DUMMY_BYTECODE}
        send_tx(w3, acc, tx, tag)
        if i < count - 1:
            pause(30, 90)


# Action table: (function, weight)
ACTIONS = [
    (act_self_transfer,        25),
    (act_multi_self,           20),
    (act_deploy_contract,      16),
    (act_deploy_then_transfer, 12),
    (act_incremental,          15),
    (act_multi_deploy,         12),
]


# ── Wallet processor ─────────────────────────────────────────────────────────
def process_wallet(idx: int):
    pk      = PRIVATE_KEYS[idx]
    proxy   = PROXIES[idx % len(PROXIES)] if PROXIES else None
    w3      = make_w3()   # RPC always direct — proxies only for browser
    acc     = Account.from_key(pk)
    tag     = f"[w{idx+1:02d} {acc.address[:8]}]"

    log.info(f"\n{tag} ── start ──")

    # Balance check
    try:
        bal = get_balance(w3, acc.address)
    except Exception as e:
        log.error(f"{tag} RPC error: {e}")
        return
    log.info(f"{tag} balance: {bal:.4f} DACC")

    # Faucet: always direct (no proxy) — cap instrumentation blocks datacenter IPs
    claim_faucet(acc.address, proxy_url=None)
    pause(10, 25)

    # Refresh balance after faucet
    try:
        bal = get_balance(w3, acc.address)
    except Exception:
        pass
    log.info(f"{tag} balance after faucet: {bal:.4f} DACC")

    if bal < 0.01:
        log.warning(f"{tag} still no balance, skipping on-chain actions")
        return

    # 2. Pick 2–4 random on-chain actions
    fns, weights = zip(*ACTIONS)
    chosen = random.choices(fns, weights=weights, k=random.randint(2, 4))
    for i, fn in enumerate(chosen):
        try:
            fn(w3, acc, tag)
        except Exception as e:
            log.error(f"{tag} {fn.__name__}: {str(e)[:120]}")
        if i < len(chosen) - 1:
            pause(60, 300)

    log.info(f"{tag} ── done ──")


# ── Main loop ────────────────────────────────────────────────────────────────
def main():
    log.info(f"DAChain Farm v2 — {len(PRIVATE_KEYS)} wallets | chain {CHAIN_ID}")

    # Quick RPC check
    w3_check = make_w3()
    if not w3_check.is_connected():
        log.error(f"Cannot reach RPC: {RPC}")
        sys.exit(1)
    log.info(f"Connected. Block #{w3_check.eth.block_number}")

    while True:
        # Shuffle wallet order each round
        order = list(range(len(PRIVATE_KEYS)))
        random.shuffle(order)
        log.info(f"\n{'='*50}")
        log.info(f"New round — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        log.info(f"{'='*50}")

        for idx in order:
            try:
                process_wallet(idx)
            except Exception as e:
                log.error(f"[w{idx+1:02d}] unexpected: {e}")

            # Random pause between wallets: 1–3 hours
            delay = random.randint(3600, 10800)
            h, m  = divmod(delay // 60, 60)
            log.info(f"Sleeping {h}h {m}m before next wallet...")
            time.sleep(delay)

        log.info("Round complete.\n")


if __name__ == "__main__":
    main()
