"""Live read-only Binance -> OKX transfer preview. No withdrawal endpoint."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal as D
import hashlib
import hmac
import os
import re
from urllib.parse import urlencode

from .spot import sources, networks

READ_PATHS = {
    'binance': {'/sapi/v1/account/apiRestrictions'},
    'okx': {'/api/v5/asset/deposit-address'},
}


def read_private(venue, path, params=None):
    if path not in READ_PATHS.get(venue,set()):
        raise ValueError('read_endpoint_not_allowed')
    key,secret=(os.environ.get(venue.upper()+s) for s in ('_API_KEY','_API_SECRET'))
    if not key or not secret: raise ValueError('API 凭据不完整')
    params=params or {}
    if venue=='binance':
        query=urlencode(dict(params,timestamp=sources.now_ms(),recvWindow=5000))
        query+='&signature='+hmac.new(secret.encode(),query.encode(),hashlib.sha256).hexdigest()
        url='https://api.binance.com'+path+'?'+query
        headers={'X-MBX-APIKEY':key}
    else:
        passphrase=os.environ.get('OKX_API_PASSPHRASE')
        if not passphrase: raise ValueError('OKX Passphrase 未配置')
        stamp=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        query=urlencode(params)
        target=path+('?' + query if query else '')
        signature=base64.b64encode(hmac.new(secret.encode(),(stamp+'GET'+target).encode(),hashlib.sha256).digest()).decode()
        url='https://www.okx.com'+target
        headers={'OK-ACCESS-KEY':key,'OK-ACCESS-SIGN':signature,
                 'OK-ACCESS-TIMESTAMP':stamp,'OK-ACCESS-PASSPHRASE':passphrase}
    try:
        return sources.request(url,headers=headers)
    except Exception:
        raise ValueError(venue+' 只读接口查询失败') from None


def decimal(value):
    n=D(str(value))
    if not n.is_finite() or n<0: raise ValueError('数值缺失或无效')
    return n


def evaluate(intent, source_data, destination_data, addresses, permissions, now):
    result=dict(intent=intent,checked_ms=now,expires_ms=now+120000,
                status='PREVIEW_ONLY',execution_enabled=False,identity_verified=False,
                blockers=[],unverified=['源账户可提现额度与风控限制',
                                       '收款地址白名单及账户绑定',
                                       '手续费实际扣款口径、Travel Rule 要求'])
    def block(reason): result['blockers'].append(reason)
    coin=intent['asset'];chain=intent['chain'];amount=decimal(intent['amount'])
    src=next((x for x in source_data if x['coin']==coin),None)
    dst=networks.parse('okx',destination_data).get(coin)
    if not src or not dst:
        block('源或目标接口未返回该币种')
    else:
        sm=networks.parse('binance',[src])[coin]
        matches=[p for p in networks.identity_paths(
            dict(sm,checked_ms=now,error=None),dict(dst,checked_ms=now,error=None),now)
            if p['chain']==chain]
        if len(matches)!=1:
            block('所选链没有唯一的同合约匹配，不能自动选择')
        else:
            p=matches[0];b,s=p['buy'],p['sell']
            result.update(identity_verified=True,contract=p['contract'],
                          source_network=b['network'],destination_network=coin+'-'+s['network'])
            if b['withdraw'] is not True: block('Binance 所选链提币关闭或状态未知')
            if s['deposit'] is not True: block('OKX 所选链充值关闭或状态未知')
            if b.get('busy'): block('Binance 所选链拥堵')
            raw=next(x for x in src['networkList'] if x['network']==b['network'])
            if raw.get('resetAddressStatus'): block('Binance 提示地址重置，需人工核对')
            for field,label in (('withdrawMin','最低提币额'),('withdrawMax','最大提币额'),
                                ('withdrawIntegerMultiple','提币步长'),('withdrawFee','提现手续费')):
                if raw.get(field) in (None,''):
                    block(label+'未返回')
            try:
                fee=decimal(raw['withdrawFee']);free=decimal(src['free'])
                minimum=decimal(raw['withdrawMin']);maximum=decimal(raw['withdrawMax'])
                step=decimal(raw['withdrawIntegerMultiple'])
                result.update(free_balance=str(free),fee=str(fee),fee_asset=coin,
                              required_balance_upper=str(amount+fee),
                              estimated_arrival_lower=str(max(D(0),amount-fee)))
                if amount<minimum: block('请求数量低于最低提币额')
                if maximum and amount>maximum: block('请求数量超过网络最大提币额')
                if step<=0 or amount%step: block('数量不符合提币步长')
                if free<amount+fee: block('源可用余额不足以覆盖数量及手续费预留')
                if amount<=fee: block('数量不足以覆盖手续费')
                if s.get('deposit_min') in (None,''):
                    block('目标最低充值额未知')
                elif amount-fee<decimal(s['deposit_min']):
                    block('保守净到账数量低于目标最低充值额')
            except (ValueError,KeyError,ArithmeticError):
                block('费用、余额或限额数据缺失/无效')
            candidates=[x for x in addresses['data'] if x.get('ccy')==coin and
                        x.get('chain')==result['destination_network'] and x.get('addr')]
            selected=[x for x in candidates if x.get('selected') is True]
            if selected:
                candidates=selected
                result['address_selection']='OKX selected=true（非提现白名单证明）'
            unique={(x['addr'],x.get('tag') or '',x.get('memo') or '',x.get('to'),
                     x.get('pmtId') or '',str(x.get('addrEx') or '')):x for x in candidates}
            if len(unique)!=1:
                block('目标所选链充值地址缺失或不唯一')
            else:
                address=next(iter(unique.values()))
                result['destination_address']=address['addr']
                result['destination_account']=address.get('to')
                tags=[str(address[k]) for k in ('tag','memo') if address.get(k)]
                if len(set(tags))>1 or address.get('pmtId') or address.get('addrEx'):
                    block('目标地址附加字段尚未支持')
                result['memo']=tags[0] if tags else None
                if raw.get('withdrawTag') and not tags: block('缺少必需的 memo/tag')
                if chain in ('ethereum','arbitrum','bsc','base','optimism','polygon','linea'):
                    if not re.fullmatch(r'0x[0-9a-fA-F]{40}',address['addr']):
                        block('目标 EVM 地址格式无效')
                else:
                    result['unverified'].append('该链地址格式尚未校验')
    if permissions.get('enableWithdrawals') is not True:
        block('Binance API 未开启提现权限或权限状态未知')
    if permissions.get('ipRestrict') is not True:
        block('Binance API IP 白名单未启用或状态未知')
    if result['blockers']: result['status']='BLOCKED'
    return result


def preflight(intent):
    now=sources.now_ms()
    if (intent['source'],intent['destination'])!=('binance','okx'):
        return dict(intent=intent,checked_ms=now,expires_ms=now+120000,status='BLOCKED',
                    execution_enabled=False,identity_verified=False,blockers=['当前只支持 Binance → OKX 预检'],unverified=[])
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            src=pool.submit(networks.signed_currencies,'binance')
            dst=pool.submit(networks.signed_currencies,'okx')
            addr=pool.submit(read_private,'okx','/api/v5/asset/deposit-address',{'ccy':intent['asset']})
            perms=pool.submit(read_private,'binance','/sapi/v1/account/apiRestrictions')
            return evaluate(intent,src.result(),dst.result(),addr.result(),perms.result(),now)
    except Exception:
        return dict(intent=intent,checked_ms=now,expires_ms=now+120000,status='BLOCKED',
                    execution_enabled=False,identity_verified=False,
                    blockers=['只读预检查询失败或响应不完整，请检查两所 API 配置/权限/网络'],unverified=[])


def render_preview(request_id, result):
    i=result['intent']
    lines=['🧪 转账只读预检 · '+request_id,
           '{} → {} | {} {} | {}'.format(i['source'],i['destination'],i['amount'],i['asset'],i['chain']),
           '状态：'+result['status']+'（未转账，不可直接执行）']
    for key,label in (('source_network','源网络'),('destination_network','目标网络'),('contract','完整合约'),
                      ('destination_address','充值地址'),('address_selection','地址选择依据'),('memo','Memo/Tag'),
                      ('destination_account','OKX 到账账户代码'),('free_balance','源可用余额（非可提现额度）'),
                      ('fee','网络手续费'),('required_balance_upper','含手续费余额预留'),
                      ('estimated_arrival_lower','按扣费情景估算净到账')):
        if result.get(key) is not None: lines.append(label+'：'+str(result[key]))
    if result.get('fee') is not None:
        lines.append('金额单位：'+i['asset']+'；扣款及到账按情景计算，非确定报价。')
    if result['blockers']: lines.extend(['阻碍：']+['• '+x for x in result['blockers']])
    if result['unverified']: lines.extend(['仍待验证：']+['• '+x for x in result['unverified']])
    checked=datetime.fromtimestamp(result['checked_ms']/1000,timezone.utc).isoformat(timespec='seconds')
    lines.append('查询时间 UTC：'+checked)
    lines.append('快照有效期 120 秒；本版本不支持确认、提现或账户划转。')
    return '\n'.join(lines)
