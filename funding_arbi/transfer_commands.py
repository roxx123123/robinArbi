"""V2 transfer command intake only: records drafts, never moves funds."""
import argparse
import json
import re
from decimal import Decimal
from uuid import uuid4

from .spot.networks import chain_id

VENUES = {'binance','okx','bybit','gate','kucoin','bitget','kraken'}


def parse_command(text):
    parts = text.split()
    if len(parts) != 6 or parts[0] != '/transfer':
        raise ValueError('格式：/transfer binance okx USDT 100 arbitrum')
    _, source, destination, asset, amount, chain = parts
    source, destination, asset = source.lower(), destination.lower(), asset.upper()
    if source not in VENUES or destination not in VENUES or source == destination:
        raise ValueError('需要两个不同的已支持 CEX，MEXC 已停用')
    if not re.fullmatch(r'[A-Z0-9]{1,20}',asset):
        raise ValueError('币种格式错误')
    if not re.fullmatch(r'[0-9]{1,18}(?:\.[0-9]{1,18})?',amount) or Decimal(amount) <= 0:
        raise ValueError('数量必须是正十进制数字，不接受 all 或科学计数法')
    chain = chain_id(chain)
    if not chain: raise ValueError('必须明确指定已识别的链')
    return dict(source=source,destination=destination,asset=asset,
                amount=format(Decimal(amount),'f'),chain=chain,
                amount_semantics='withdrawal_request_amount',
                identity_verified=False,execution_enabled=False)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS transfer_requests(
        id TEXT PRIMARY KEY, chat_id INTEGER, message_id INTEGER,
        user_id INTEGER, created_at INTEGER, state TEXT, intent TEXT,
        UNIQUE(chat_id,message_id))""")


def authorize_message(update, *, allowed_chat_id, allowed_user_id, now):
    if not allowed_chat_id or not allowed_user_id:
        raise ValueError('未配置操作员 chat_id / user_id')
    m = update.get('message') or {}
    if (m.get('chat',{}).get('id') != allowed_chat_id or
            m.get('from',{}).get('id') != allowed_user_id or
            m.get('chat',{}).get('type') != 'private' or m.get('from',{}).get('is_bot')):
        raise ValueError('未授权的操作员或聊天')
    if any(k in m for k in ('forward_origin','forward_date','forward_from','sender_chat','via_bot')):
        raise ValueError('不接受转发或代发指令')
    if type(m.get('date')) is not int or not 0 <= now-m['date'] <= 120:
        raise ValueError('指令过期或时间异常')
    if type(m.get('message_id')) is not int or m['message_id'] <= 0:
        raise ValueError('缺少有效消息 ID')
    return m


def accept_update(db, update, *, allowed_chat_id, allowed_user_id, now):
    """Accept only messages returned by the authenticated Telegram API receiver."""
    m = authorize_message(update,allowed_chat_id=allowed_chat_id,allowed_user_id=allowed_user_id,now=now)
    intent = parse_command(m.get('text',''))
    with db:
        db.execute('INSERT OR IGNORE INTO transfer_requests VALUES(?,?,?,?,?,?,?)',
                   (uuid4().hex,allowed_chat_id,m['message_id'],allowed_user_id,
                    now,'AWAITING_PREFLIGHT',json.dumps(intent)))
        row = db.execute('SELECT id,state,intent FROM transfer_requests WHERE chat_id=? AND message_id=?',
                         (allowed_chat_id,m['message_id'])).fetchone()
        if json.loads(row[2]) != intent:
            raise ValueError('重复消息的指令内容不一致')
    return dict(id=row[0],state=row[1],intent=json.loads(row[2]))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',help='Quoted /transfer command; local syntax preview only')
    args=parser.parse_args()
    try:
        result=parse_command(args.command)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(dict(mode='syntax_preview_only',intent=result),ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
