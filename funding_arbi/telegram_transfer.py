"""Telegram transfer preflight worker: no trading, withdrawals, or transfers."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .env import load_local_env
from .transfer_commands import initialize as initialize_requests, accept_update, authorize_message, parse_command
from .transfer_preflight import preflight, render_preview
from .spot.presentation import chunks
from .spot_monitor import lock_database

HELP = ('只读转账预检，不会移动资金。\n'
        '/transfer binance okx USDT 100 arbitrum\n'
        '/status 请求ID\n'
        '当前仅 Binance → OKX；数量为提现请求数量；必须指定链。\n'
        '不支持 /confirm 或任意收款地址。')


def telegram(token, method, params=None):
    if method not in ('getMe','getWebhookInfo','getUpdates','sendMessage'):
        raise ValueError('unsupported Telegram method')
    req=Request('https://api.telegram.org/bot'+token+'/'+method,
                data=json.dumps(params or {}).encode(),headers={'Content-Type':'application/json'})
    try:
        with urlopen(req,timeout=35) as response: result=json.load(response)
    except HTTPError as exc:
        raise RuntimeError('Telegram HTTP '+str(exc.code)) from None
    except Exception:
        raise RuntimeError('Telegram 网络请求失败') from None
    if not result.get('ok'): raise RuntimeError('Telegram 接口拒绝请求')
    return result['result']


def initialize(db, bot_id):
    initialize_requests(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tg_transfer_meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS tg_transfer_inbox(
            update_id INTEGER PRIMARY KEY,payload TEXT,state TEXT,
            reply TEXT,sent_parts INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS transfer_previews(
            request_id TEXT PRIMARY KEY,result TEXT);
    """)
    old=db.execute("SELECT value FROM tg_transfer_meta WHERE key='bot_id'").fetchone()
    if old and old[0]!=str(bot_id): raise ValueError('此数据库已绑定其他 Bot')
    with db:
        db.execute("INSERT OR IGNORE INTO tg_transfer_meta VALUES('bot_id',?)",(str(bot_id),))
        db.execute("INSERT OR IGNORE INTO tg_transfer_meta VALUES('offset','0')")


def enqueue(db, updates):
    # Store the entire batch before acknowledging any updates with a new offset.
    with db:
        old=int(db.execute("SELECT value FROM tg_transfer_meta WHERE key='offset'").fetchone()[0])
        offset=old
        for u in updates:
            uid=u['update_id']
            if type(uid) is not int: raise ValueError('invalid update id')
            if uid<old: continue
            db.execute('INSERT OR IGNORE INTO tg_transfer_inbox(update_id,payload,state) VALUES(?,?,?)',
                       (uid,json.dumps(u),'pending'))
            offset=max(offset,uid+1)
        db.execute("UPDATE tg_transfer_meta SET value=? WHERE key='offset'",(str(offset),))


def handle(db, update, chat_id, user_id, now, backend=None):
    if backend is not None:
        from .telegram_actions import handle as handle_action
        return handle_action(db,update,chat_id,user_id,now,backend)
    m=authorize_message(update,allowed_chat_id=chat_id,allowed_user_id=user_id,now=now)
    text=m.get('text','')
    if text in ('/start','/help'): return HELP
    if text.startswith('/status '):
        request_id=text.split(maxsplit=1)[1]
        row=db.execute("""SELECT p.result FROM transfer_previews p JOIN transfer_requests r
                          ON r.id=p.request_id WHERE r.id=? AND r.chat_id=? AND r.user_id=?""",
                       (request_id,chat_id,user_id)).fetchone()
        if not row: return '未找到该请求的预检结果'
        result=json.loads(row[0])
        stale='⚠️ 该预检已过期，请重新发送 /transfer。\n' if result['expires_ms']<now*1000 else ''
        return stale+render_preview(request_id,result)
    if not text.startswith('/transfer '): return HELP
    request=accept_update(db,update,allowed_chat_id=chat_id,allowed_user_id=user_id,now=now)
    old=db.execute('SELECT result FROM transfer_previews WHERE request_id=?',(request['id'],)).fetchone()
    if old:
        result=json.loads(old[0])
    else:
        result=preflight(request['intent'])
        with db:
            db.execute('INSERT INTO transfer_previews VALUES(?,?)',(request['id'],json.dumps(result)))
            db.execute('UPDATE transfer_requests SET state=? WHERE id=?',(result['status'],request['id']))
    return render_preview(request['id'],result)


def process(db, token, chat_id, user_id, backend=None):
    pending=db.execute("SELECT update_id,payload,state,reply,sent_parts FROM tg_transfer_inbox WHERE state IN ('pending','reply') ORDER BY update_id").fetchall()
    for uid,payload,state,reply,sent in pending:
        update=json.loads(payload);m=update.get('message') or {}
        # Never disclose even a saved reply to a different configured operator.
        if (m.get('chat',{}).get('id')!=chat_id or m.get('from',{}).get('id')!=user_id
                or m.get('chat',{}).get('type')!='private' or m.get('from',{}).get('is_bot')):
            with db: db.execute("UPDATE tg_transfer_inbox SET state='ignored' WHERE update_id=?",(uid,))
            continue
        if state=='pending':
            try:
                reply=handle(db,update,chat_id,user_id,int(time.time()),backend)
            except ValueError as exc:
                reply='指令未受理：'+str(exc)
            with db:
                db.execute("UPDATE tg_transfer_inbox SET state='reply',reply=? WHERE update_id=?",(reply,uid))
        parts=list(chunks(reply,1800))
        if parts: parts[-1]+='\n\n～～～～ 本次通知结束 ～～～～'
        for index in range(sent,len(parts)):
            telegram(token,'sendMessage',{'chat_id':chat_id,'text':parts[index]})
            with db:
                db.execute('UPDATE tg_transfer_inbox SET sent_parts=? WHERE update_id=?',(index+1,uid))
            time.sleep(1.1)
        with db: db.execute("UPDATE tg_transfer_inbox SET state='sent' WHERE update_id=?",(uid,))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',default='data/transfer_requests.sqlite3')
    parser.add_argument('--actions',action='store_true',help='enable manual action planning; live writes also require local policy live=true')
    parser.add_argument('--once',action='store_true',help='receive one batch and exit')
    parser.add_argument('--preview',help='run a live read-only preflight locally, without Telegram')
    args=parser.parse_args()
    load_local_env()
    if args.preview:
        try: result=preflight(parse_command(args.preview))
        except ValueError as exc: parser.error(str(exc))
        print(render_preview('local',result))
        return
    token=os.environ.get('TELEGRAM_BOT_TOKEN')
    try:
        chat_id=int(os.environ.get('TELEGRAM_CHAT_ID',''))
        user_id=int(os.environ.get('TELEGRAM_OPERATOR_USER_ID',''))
        if not token or chat_id<=0 or user_id<=0: raise ValueError()
    except ValueError:
        parser.error('配置 TELEGRAM_BOT_TOKEN、正数私聊 TELEGRAM_CHAT_ID 和 TELEGRAM_OPERATOR_USER_ID')
    me=telegram(token,'getMe')
    if telegram(token,'getWebhookInfo').get('url'):
        parser.error('该 Bot 已配置 webhook；本程序不自动删除，请解决接收方式冲突后再启动')
    lock_dir=Path(__file__).resolve().parent.parent/'data'
    lock_dir.mkdir(parents=True,exist_ok=True)
    lock=open(lock_dir/('telegram-transfer-'+str(me['id'])+'.lock'),'a+b')
    try:
        lock_database(lock)
    except OSError:
        lock.close()
        parser.error('同一 Bot 的指令接收进程已运行')
    Path(args.db).parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(args.db);db.execute('PRAGMA journal_mode=WAL')
    try:
        initialize(db,me['id'])
        backend=None
        if args.actions:
            from .action_backend import Backend
            backend=Backend()
            from .telegram_actions import recover_checks
            recover_checks(db)
        print('Telegram 手动操作接收已启动；执行开关由本地策略控制。' if backend else 'Telegram 只读预检接收已启动；不执行资金操作。',flush=True)
        while True:
            process(db,token,chat_id,user_id,backend)
            offset=int(db.execute("SELECT value FROM tg_transfer_meta WHERE key='offset'").fetchone()[0])
            updates=telegram(token,'getUpdates',{'offset':offset,'timeout':0 if args.once else 25,
                                                'allowed_updates':['message'],'limit':100})
            enqueue(db,updates)
            process(db,token,chat_id,user_id,backend)
            if args.once: break
    except KeyboardInterrupt:
        print('已停止 Telegram 预检接收。')
    except (RuntimeError,ValueError) as exc:
        print(str(exc)+'；已落库请求保留，修复后重启可恢复。')
        raise SystemExit(1) from None
    finally:
        db.close();lock.close()


if __name__=='__main__':
    main()
