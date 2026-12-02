"""Durable manual action plans. Confirmation never retries an ambiguous write."""
import hashlib
import json
from pathlib import Path
import re
import time
from uuid import uuid4
from decimal import Decimal as D

from .transfer_commands import authorize_message, parse_command as parse_transfer

VENUES = {'binance','okx','bybit','bitget','gate','kucoin','kraken','hyperliquid'}
DEFAULT_POLICY = {'live':False, 'max_order_quote':'100', 'max_transfer_usdt':'100',
                  'daily_limit':'500', 'routes':[]}


def policy():
    path=Path(__file__).resolve().parent.parent/'data/execution_policy.json'
    value=dict(DEFAULT_POLICY)
    if path.exists(): value.update(json.loads(path.read_text(encoding='utf-8-sig')))
    if type(value['live']) is not bool: raise ValueError('live 必须为布尔值')
    for k in ('max_order_quote','max_transfer_usdt','daily_limit'):
        if not D(str(value[k])).is_finite() or D(str(value[k]))<=0: raise ValueError('额度配置无效')
    return value


def parse(text):
    p=text.split()
    if p and p[0]=='/transfer':
        result=parse_transfer(text)
        if result['asset']!='USDT': raise ValueError('本版跨所转账仅支持 USDT')
        return dict(result,kind='transfer')
    if len(p)!=5 or p[0] not in ('/buy','/sell'):
        raise ValueError('格式：/buy binance ETH/USDT 0.01 bid1 或 /sell binance ETH/USDT 0.01 ask1')
    _,venue,symbol,quantity,price=p
    if venue not in VENUES: raise ValueError('该交易所尚未支持执行')
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._-]*/(?:USDT|USDC)',symbol):
        raise ValueError('必须使用现货 BASE/USDT 或 BASE/USDC，不接受合约符号')
    def positive(x):
        return bool(re.fullmatch(r'[0-9]{1,18}(?:\.[0-9]{1,18})?',x)) and D(x)>0
    if not positive(quantity): raise ValueError('数量必须为明确正数，不支持 all')
    if price not in ('ask1','bid1') and not positive(price): raise ValueError('价格必须为正数或 ask1/bid1')
    return dict(kind='trade',venue=venue,symbol=symbol,side=p[0][1:],quantity=quantity,price=price)


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS manual_actions(
        id TEXT PRIMARY KEY, chat INTEGER, user INTEGER, message INTEGER,
        created INTEGER, expires INTEGER, state TEXT, intent TEXT, plan TEXT,
        policy_hash TEXT, result TEXT, UNIQUE(chat,message))''')
    db.commit()


def recover_checks(db):
    initialize(db)
    # A write is only possible after the separate durable SUBMITTING transition.
    with db:
        db.execute("UPDATE manual_actions SET state='BLOCKED',result='复查中断，请重新预览' WHERE state='CHECKING'")


def digest(p):
    return hashlib.sha256(json.dumps(p,sort_keys=True).encode()).hexdigest()


def render(row):
    rid,_,_,_,created,expires,state,intent,plan,_,result=row
    lines=['手动操作 · '+rid, '状态：'+state]
    if plan: lines.append(json.dumps(json.loads(plan),ensure_ascii=False,indent=2))
    if result: lines.append('结果：'+result)
    if state=='READY':
        lines += ['计划有效期120秒，价格和数量固定；确认后可能产生真实资金操作。',
                  '/confirm '+rid, '/cancel '+rid]
    lines.append('/status '+rid)
    return '\n'.join(lines)


HELP = ('手动操作：先预览，再确认。默认执行开关关闭。\n'
        '/buy binance ETH/USDT 0.01 bid1\n/sell binance ETH/USDT 0.01 ask1\n'
        '/buy hyperliquid HYPE/USDC 1 bid1\n'
        '/transfer bybit okx USDT 10 arbitrum\n'
        '/confirm 请求ID\n/status 请求ID\n/cancel 请求ID\n'
        '/cancel 只取消尚未提交的计划，不撤交易所挂单。\n'
        '现货限价 maker，不追价；超时未知结果禁止重试。')


def handle(db,update,chat_id,user_id,now,backend,settings=None):
    m=authorize_message(update,allowed_chat_id=chat_id,allowed_user_id=user_id,now=now)
    initialize(db)
    cfg=policy() if settings is None else settings
    text=m.get('text',''); parts=text.split()
    if text in ('/help','/start'): return HELP
    if parts and parts[0] in ('/confirm','/cancel','/status'):
        if len(parts)!=2: raise ValueError('需要请求ID')
        rid=parts[1]
        row=db.execute('SELECT * FROM manual_actions WHERE id=? AND chat=? AND user=?',(rid,chat_id,user_id)).fetchone()
        if not row: raise ValueError('未找到本操作员的请求')
        state=row[6]; intent=json.loads(row[7]); plan=json.loads(row[8]) if row[8] else None
        if parts[0]=='/cancel' and state=='READY':
            with db: db.execute("UPDATE manual_actions SET state='CANCELLED' WHERE id=? AND state='READY'",(rid,))
        elif parts[0]=='/status' and state in ('SUBMITTING','UNKNOWN','SUBMITTED'):
            try: result=backend.status(intent,plan,rid,json.loads(row[10]) if row[10] and row[10].startswith('{') else None)
            except Exception: result=None
            if result:
                with db: db.execute("UPDATE manual_actions SET state='SUBMITTED',result=? WHERE id=?",(json.dumps(result,ensure_ascii=False),rid))
        elif parts[0]=='/confirm' and state=='READY':
            if not cfg['live']: raise ValueError('执行开关关闭；可预览，不能提交')
            if now>=row[5] or time.time()>=row[5]: raise ValueError('计划已过期，请重新下指令')
            if digest(cfg)!=row[9]: raise ValueError('执行策略已变化，请重新预览')
            # A single transaction reserves daily budget and submission ownership.
            db.execute('BEGIN IMMEDIATE')
            try:
                if db.execute("SELECT 1 FROM manual_actions WHERE state IN ('CHECKING','SUBMITTING','UNKNOWN') LIMIT 1").fetchone():
                    raise ValueError('存在未确认结果，先 /status 核对；不可重发')
                used=sum((D(json.loads(p[0])['budget']) for p in db.execute(
                    "SELECT plan FROM manual_actions WHERE created>=? AND state='SUBMITTED'",(now-now%86400,))),D(0))
                if used+D(plan['budget'])>D(cfg['daily_limit']): raise ValueError('超过每日额度')
                changed=db.execute("UPDATE manual_actions SET state='CHECKING',created=? WHERE id=? AND state='READY'",(now,rid)).rowcount
                if changed!=1: raise ValueError('计划已被其他确认处理')
                db.commit()
            except Exception:
                db.rollback(); raise
            try:
                backend.validate(intent,plan,cfg)
                if settings is None and digest(policy())!=digest(cfg):
                    raise ValueError('执行策略在复查期间发生变化')
                if time.time()>=row[5]: raise ValueError('复查完成时计划已过期')
            except Exception:
                with db: db.execute("UPDATE manual_actions SET state='BLOCKED',result=? WHERE id=?",('提交前复查失败，请重新预览',rid))
            else:
                with db: db.execute("UPDATE manual_actions SET state='SUBMITTING' WHERE id=?",(rid,))
                try:
                    result=backend.submit(intent,plan,rid)
                    if not result or not result.get('id'): raise ValueError('Missing acknowledgement')
                except Exception:
                    with db: db.execute("UPDATE manual_actions SET state='UNKNOWN',result=? WHERE id=?",('提交结果未知，不自动重试；先查询交易所记录',rid))
                else:
                    with db: db.execute("UPDATE manual_actions SET state='SUBMITTED',result=? WHERE id=?",(json.dumps(result,ensure_ascii=False),rid))
        row=db.execute('SELECT * FROM manual_actions WHERE id=?',(rid,)).fetchone()
        return render(row)
    intent=parse(text)
    old=db.execute('SELECT * FROM manual_actions WHERE chat=? AND message=?',(chat_id,m['message_id'])).fetchone()
    if old:
        if json.loads(old[7])!=intent: raise ValueError('重复消息内容不同')
        return render(old)
    rid=uuid4().hex
    try:
        plan=backend.preview(intent,cfg)
        state,result='READY',None
    except Exception as exc:
        plan=None;state='BLOCKED'
        # Backend only exposes intentionally safe validation errors.
        result=str(exc) if isinstance(exc,ActionError) else '预检失败：'+type(exc).__name__+'（凭据、接口或网络异常）'
    with db: db.execute('INSERT INTO manual_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        (rid,chat_id,user_id,m['message_id'],now,now+120,state,json.dumps(intent),
         json.dumps(plan) if plan else None,digest(cfg),result))
    return render(db.execute('SELECT * FROM manual_actions WHERE id=?',(rid,)).fetchone())


class ActionError(ValueError):
    pass
