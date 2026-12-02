"""Shared local credential loading; values never logged or executed."""
import os
import shlex
from pathlib import Path

CREDENTIAL_VENUES = (
    'binance', 'okx', 'bybit', 'bitget', 'gate', 'kucoin', 'mexc', 'kraken',
    'hyperliquid', 'aster', 'lighter', 'uniswap', 'pancakeswap', 'raydium',
    'orca', 'curve', 'jupiter',
)


def load_local_env(path=None):
    """Load simple credential assignments without executing shell code."""
    path = Path(path) if path else Path(__file__).resolve().parent.parent / '.env'
    if not path.exists(): return
    allowed = {v.upper()+suffix for v in CREDENTIAL_VENUES
               for suffix in ('_API_KEY','_API_SECRET','_API_PASSPHRASE')}
    allowed.add('HYPERLIQUID_WALLET_ADDRESS')
    allowed.update(('TELEGRAM_BOT_TOKEN','TELEGRAM_CHAT_ID','TELEGRAM_OPERATOR_USER_ID','JUPITER_API_KEY',
                    'WALLET_EVM_PRIVATE_KEY','WALLET_SOLANA_PRIVATE_KEY'))
    allowed.update('DERIBIT_'+network+suffix for network in ('MAINNET','TESTNET')
                   for suffix in ('_CLIENT_ID','_CLIENT_SECRET'))
    for lineno,line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(),1):
        line = line.strip()
        if not line or line.startswith('#'): continue
        if line.startswith('export '): line = line[7:].lstrip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or key not in allowed: continue
        try:
            parsed = shlex.split(value, comments=True, posix=True)
            if len(parsed) > 1: raise ValueError()
        except ValueError:
            raise ValueError('.env invalid quoted value at line {}'.format(lineno)) from None
        if parsed and key not in os.environ:
            os.environ[key] = parsed[0]

