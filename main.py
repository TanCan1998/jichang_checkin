import asyncio
import os
import re
import subprocess
import sys
import time
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import requests

import imap_code

TIMEOUT = 30
TRAFFIC_UNITS = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3, 'TB': 1024 ** 4}
DEFAULT_CAPTCHA_ID = 'cc96d05ba8b60f9112f76e18526fcb73'
CAPTCHA_FIELDS = ('lot_number', 'captcha_output', 'pass_token', 'gen_time')
CAPTCHA_KEYWORDS = ('验证码', 'captcha', 'geetest', '验证失败', '验证结果', '人机')
MAX_CAPTCHA_ATTEMPTS = 3
MAX_CAPTCHA_LOADS = 20
CAPTCHA_RELOAD_DELAY = 0.4
COOKIE_EXPIRED_STATUS = (401, 403)
LOGIN_FAILURE_KEYWORDS = (
    '未登录', '请先登录', '请登录', '登录已过期', '登录失效', '登录状态', '重新登录',
    'unauthorized', 'not logged', 'not login', 'session expired', 'expired session',
)


class LoginError(RuntimeError):
    pass


class PageTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.subscription_url = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get('id') == 'universal-sub-link':
            self.subscription_url = attrs.get('value')

    def handle_data(self, data):
        self.parts.append(data)


class LoginFormParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.csrf = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get('name')
        if tag == 'input' and name and attrs.get('type', '').lower() == 'hidden':
            self.fields[name] = attrs.get('value', '')
        if tag == 'meta' and name == 'csrf-token':
            self.csrf = attrs.get('content')


def secret_lines(name):
    """把一个 Secret 按行拆成列表，忽略末尾空行，保留账号顺序。"""
    lines = os.environ.get(name, '').splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return [line.strip() for line in lines]


def load_config():
    url = os.environ.get('URL', '').strip().rstrip('/')
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('请在 Secrets.URL 中填写有效的网站地址')

    cookies = secret_lines('COOKIE')
    if any('=' not in line for line in cookies if line):
        raise ValueError('请在 Secrets.COOKIE 中填写请求头 Cookie，每个账号一行')

    emails = secret_lines('EMAIL')
    passwords = secret_lines('PASSWORD')
    if len(emails) != len(passwords):
        raise ValueError('请在 Secrets.EMAIL 和 PASSWORD 中按账号顺序成对填写，每个账号一行')
    if any(not email for email in emails):
        raise ValueError('Secrets.EMAIL 中不能有空行')
    if any(not password for password in passwords):
        raise ValueError('Secrets.PASSWORD 中不能有空行')

    if cookies and emails and len(cookies) > len(emails):
        raise ValueError('Secrets.COOKIE 的账号数量不能多于 EMAIL / PASSWORD，请按相同顺序排列')
    if not cookies and not emails:
        raise ValueError(
            '请至少填写 Secrets.COOKIE（Cookie 登录）或 Secrets.EMAIL + PASSWORD（账号密码自动续期）'
        )

    accounts = []
    for index in range(max(len(cookies), len(emails))):
        cookie = cookies[index] if index < len(cookies) else None
        accounts.append({
            'cookie': cookie or None,
            'email': emails[index] if index < len(emails) else None,
            'password': passwords[index] if index < len(passwords) else None,
        })
    return url, accounts


def already_checked_in(message):
    return any(text in message for text in ('已经签到', '已签到', '已经签过', '已签过'))


def response_ok(result):
    if str(result.get('phase', '')).lower() == 'authenticated':
        return True
    return str(result.get('ret', '')).lower() in ('1', 'true')


def parse_traffic(value):
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if not isinstance(value, str):
        return None
    match = re.search(r'([\d,.]+)\s*(B|KB|MB|GB|TB)?', value, re.IGNORECASE)
    if not match:
        return None
    try:
        amount = float(match.group(1).replace(',', ''))
    except ValueError:
        return None
    unit = (match.group(2) or 'B').upper()
    return int(amount * TRAFFIC_UNITS[unit])


def find_value(data, names, convert):
    names = {name.lower().replace('_', '') for name in names}
    if isinstance(data, dict):
        for key, value in data.items():
            if key.lower().replace('_', '') in names:
                parsed = convert(value)
                if parsed is not None:
                    return parsed
        for value in data.values():
            parsed = find_value(value, names, convert)
            if parsed is not None:
                return parsed
    elif isinstance(data, list):
        for value in data:
            parsed = find_value(value, names, convert)
            if parsed is not None:
                return parsed
    return None


def extract_checkin_stats(result, message):
    traffic_info = find_value(result, ('trafficInfo',), lambda value: value)
    reward = find_value(result, (
        'checkin_traffic', 'checkinTraffic', 'traffic_reward', 'trafficReward',
        'reward_traffic', 'rewardTraffic', 'trafficInfo',
    ), parse_traffic)
    if reward is None and traffic_info is not None:
        reward = find_value(
            traffic_info, ('reward', 'traffic', 'amount', 'value'), parse_traffic,
        )
    if reward is None:
        match = re.search(
            r'(?:获得了?|奖励(?:为)?|增加了?)\s*([\d,.]+\s*(?:B|KB|MB|GB|TB)?)',
            message, re.IGNORECASE,
        )
        if match:
            reward = parse_traffic(match.group(1))

    def parse_days(value):
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    checkin_days = find_value(result, (
        'checkin_days', 'checkinDays', 'total_checkin_days', 'totalCheckinDays',
        'checkin_count', 'checkinCount', 'total_checkin_count', 'totalCheckinCount',
    ), parse_days)
    if checkin_days is None:
        match = re.search(
            r'(?:累计签到|连续签到|已签到)\s*(\d+)\s*天',
            message,
        )
        if match:
            checkin_days = int(match.group(1))
    quota = find_value(result, (
        'transfer_enable', 'transferEnable', 'total_traffic', 'totalTraffic',
    ), parse_traffic)
    remaining = find_value(result, (
        'remaining_traffic', 'remainingTraffic', 'traffic_left', 'trafficLeft',
    ), parse_traffic)
    if remaining is None and quota is not None:
        uploaded = find_value(result, ('u', 'upload', 'uploaded'), parse_traffic)
        downloaded = find_value(result, ('d', 'download', 'downloaded'), parse_traffic)
        if uploaded is not None and downloaded is not None:
            remaining = max(0, quota - uploaded - downloaded)
    return {
        'checkin_days': checkin_days,
        'reward': reward,
        'remaining': remaining,
        'quota': quota,
    }


def parse_account_page(html):
    parser = PageTextParser()
    parser.feed(html)
    text = ' '.join(' '.join(parser.parts).split())

    def labeled_traffic(label):
        match = re.search(
            rf'{label}\s*[:：]?\s*([\d,.]+\s*(?:B|KB|MB|GB|TB)?)',
            text,
            re.IGNORECASE,
        )
        return parse_traffic(match.group(1)) if match else None

    remaining = labeled_traffic(r'(?:剩余流量|可用流量)')
    quota = labeled_traffic(r'(?:总流量|流量总计|流量额度)')
    if remaining is None and quota is not None:
        total_used = labeled_traffic(r'(?:已用流量|当前用量)')
        if total_used is not None:
            remaining = max(0, quota - total_used)
    return {
        'remaining': remaining,
        'quota': quota,
        'subscription_url': parser.subscription_url,
    }


def parse_subscription_traffic(data):
    if not isinstance(data, dict):
        return {}
    quota = parse_traffic(data.get('total_traffic'))
    uploaded = parse_traffic(data.get('used_upload_traffic'))
    downloaded = parse_traffic(data.get('used_download_traffic'))
    if quota is None or uploaded is None or downloaded is None:
        return {}
    return {'quota': quota, 'remaining': max(0, quota - uploaded - downloaded)}


def fetch_account_traffic(session, url):
    response = session.get(f'{url}/user', timeout=TIMEOUT)
    response.raise_for_status()
    stats = parse_account_page(response.text)
    subscription_url = stats.pop('subscription_url')
    if not subscription_url:
        return stats

    subscription_url = urljoin(url + '/', subscription_url)
    site_origin = urlsplit(url)
    subscription_origin = urlsplit(subscription_url)
    if (
        subscription_origin.scheme != site_origin.scheme
        or subscription_origin.hostname != site_origin.hostname
        or subscription_origin.port != site_origin.port
    ):
        return stats

    response = session.get(
        f'{subscription_url.rstrip("/")}/json', timeout=TIMEOUT,
    )
    response.raise_for_status()
    stats.update(parse_subscription_traffic(response.json()))
    return stats


def format_traffic(value):
    if value is None:
        return '未返回'
    amount = float(value)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if amount < 1024 or unit == 'TB':
            return f'{amount:.2f}'.rstrip('0').rstrip('.') + f' {unit}'
        amount /= 1024


def notify(content):
    key = os.environ.get('SCKEY', '').strip()
    if not key:
        return
    try:
        response = requests.post(
            f'https://sctapi.ftqq.com/{key}.send',
            data={'title': '机场签到', 'desp': content}, timeout=TIMEOUT,
        )
        response.raise_for_status()
        if response.json().get('code') != 0:
            raise ValueError('推送服务返回失败')
        print('推送成功')
    except Exception as exc:
        print(f'推送失败：{type(exc).__name__}')


def create_cookie_session():
    from curl_cffi import requests as browser_requests
    return browser_requests.Session(impersonate='chrome')


def describe_error(exc):
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    return f'HTTP {status}' if status else type(exc).__name__


def session_cookie_header(session):
    """把登录后会话里的 Cookie 还原成请求头格式，用于回写 Secrets.COOKIE。"""
    cookies = session.cookies
    try:
        items = list(cookies.get_dict().items())
    except AttributeError:
        items = [(cookie.name, cookie.value) for cookie in cookies]
    return '; '.join(f'{name}={value}' for name, value in items)


def cookie_expired(response):
    if response.status_code in COOKIE_EXPIRED_STATUS:
        return True
    return 'auth/login' in str(getattr(response, 'url', ''))


def attempt_checkin(session, url):
    """执行签到，返回 (success, content, stats, expired)。"""
    empty = extract_checkin_stats({}, '')
    response = session.post(f'{url}/user/checkin', timeout=TIMEOUT)
    if cookie_expired(response):
        return False, '登录状态已失效', empty, True
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        return False, '签到接口未返回 JSON，登录状态可能已失效', empty, True
    if not isinstance(result, dict):
        return False, '签到接口返回格式异常', empty, False
    message = str(result.get('msg', ''))
    lowered = message.lower()
    expired = not response_ok(result) and any(word in lowered for word in LOGIN_FAILURE_KEYWORDS)
    if already_checked_in(message):
        success, content = True, '今日已签到'
    elif response_ok(result):
        success, content = True, '签到成功'
    elif expired:
        success = False
        content = f'登录状态已失效（{message}）' if message else '登录状态已失效'
    else:
        success, content = False, '签到接口返回失败，请检查 Cookie 或站点状态'
    return success, content, extract_checkin_stats(result, message), expired


def collect_account_traffic(session, url, order, stats):
    try:
        page_stats = fetch_account_traffic(session, url)
    except Exception as exc:
        print(f'账号 {order}：读取账户流量失败（{describe_error(exc)}）')
        return
    stats.update({key: value for key, value in page_stats.items() if value is not None})


def sign_with_cookie(url, cookie, order=1):
    """只用已填写的 Cookie 签到，返回 (success, content, stats, expired)。"""
    try:
        with create_cookie_session() as session:
            session.headers.update({'Cookie': cookie, 'origin': url, 'referer': f'{url}/user'})
            success, content, stats, expired = attempt_checkin(session, url)
            if not expired:
                collect_account_traffic(session, url, order, stats)
            return success, content, stats, expired
    except Exception as exc:
        return (
            False,
            f'Cookie 签到失败：{describe_error(exc)}，请检查会话是否过期或网络是否正常',
            extract_checkin_stats({}, ''),
            False,
        )


def decode_login_html(html):
    import base64

    for _ in range(3):
        match = re.search(r'''\boriginBody\s*=\s*['"]([A-Za-z0-9+/=]+)['"]''', html)
        if not match:
            break
        try:
            html = base64.b64decode(match.group(1)).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            break
    return html


def captcha_required(result):
    if str(result.get('result', '')).lower() in ('captcha_failed', 'captcha_required'):
        return True
    message = str(result.get('msg', '')).lower()
    return any(word in message for word in CAPTCHA_KEYWORDS)


def solve_geetest(captcha_id):
    """用 wulu-geetest-bypass 求 GeeTest v4；只提交 word/ai 题型，其余换题重试。"""
    try:
        from wulu_geetest_bypass import Geetest
    except ImportError:
        raise LoginError(
            '站点登录需要人机验证码，但缺少 wulu-geetest-bypass 依赖，'
            '请先执行 pip install -r requirements.txt'
        )
    try:
        return asyncio.run(_solve_geetest(captcha_id, Geetest))
    except LoginError:
        raise
    except Exception as exc:
        raise LoginError(f'GeeTest 验证码求解失败：{type(exc).__name__}')


async def _solve_geetest(captcha_id, client_cls):
    client = client_cls(captcha_id=captcha_id, risk_type='ai', lang='zh')
    seen = set()
    word_attempts = 0
    for _ in range(MAX_CAPTCHA_LOADS):
        try:
            data = await client.load()
        except Exception as exc:
            if type(exc).__name__ == 'RateLimitError':
                raise LoginError('GeeTest 请求被限流，请稍后重试或改用有效 Cookie')
            print(f'GeeTest 换题失败：{type(exc).__name__}')
            time.sleep(CAPTCHA_RELOAD_DELAY)
            continue
        kind = str(data.get('captcha_type') or 'unknown')
        seen.add(kind)
        if kind not in ('word', 'ai'):
            time.sleep(CAPTCHA_RELOAD_DELAY)
            continue
        if kind == 'word':
            word_attempts += 1
        try:
            response = await client.verify(data)
        except Exception as exc:
            print(f'GeeTest {kind} 校验异常：{type(exc).__name__}')
            continue
        payload = response.get('data') or {}
        seccode = payload.get('seccode') or {}
        if payload.get('result') == 'success' and all(
            seccode.get(key) for key in CAPTCHA_FIELDS
        ):
            return seccode
        print(f'GeeTest {kind} 未通过（word 第 {word_attempts}/{MAX_CAPTCHA_ATTEMPTS} 次）')
        if word_attempts >= MAX_CAPTCHA_ATTEMPTS:
            break
        time.sleep(CAPTCHA_RELOAD_DELAY)
    kinds = '、'.join(sorted(seen)) or '未知'
    raise LoginError(f'GeeTest 验证码求解失败（遇到题型：{kinds}），请改用有效 Cookie')


def solve_captcha(html):
    """站点开启 GeeTest 时求解验证码，返回登录表单需要的 captcha_result 字段。"""
    match = re.search(
        r'''(?:captchaId|captcha_id)\s*['"]?\s*[:=]\s*['"]([a-f0-9]{32})['"]''',
        html,
    )
    captcha_id = match.group(1) if match else DEFAULT_CAPTCHA_ID
    seccode = solve_geetest(captcha_id)
    return {f'captcha_result[{key}]': seccode[key] for key in CAPTCHA_FIELDS}


def submit_login(session, url, data):
    response = session.post(f'{url}/auth/login', data=data, timeout=TIMEOUT)
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise LoginError('登录接口未返回 JSON，站点登录流程可能已变更')
    if not isinstance(result, dict):
        raise LoginError('登录接口返回格式异常')
    return result


def login_error_message(result, email, password):
    message = str(result.get('msg') or result.get('result') or '无错误说明')
    message = unescape(re.sub(r'<[^>]+>', ' ', message))
    for value in (email, password):
        if value:
            message = message.replace(value, '[已隐藏]')
    return ' '.join(message.split())[:200]


def provided_email_code(order):
    """One-off codes for manual runs: Secrets.EMAIL_CODE = code1,code2."""
    raw = os.environ.get('EMAIL_CODE', '').replace('\n', ',')
    codes = [code.strip() for code in raw.split(',') if code.strip()]
    return codes[order - 1] if 0 <= order - 1 < len(codes) else None


def login_with_credentials(url, email, password, email_code=None, order=1):
    """用账号密码登录，返回已登录的会话；失败抛异常。"""
    session = create_cookie_session()
    mailbox = None
    try:
        session.headers.update({
            'origin': url,
            'referer': f'{url}/auth/login',
            'x-requested-with': 'XMLHttpRequest',
            'accept': 'application/json, text/javascript, */*; q=0.01',
        })
        page = session.get(f'{url}/auth/login', timeout=TIMEOUT)
        page.raise_for_status()
        if not email_code:
            try:
                mailbox = imap_code.prepare(email, urlsplit(url).hostname, order)
            except Exception as exc:
                print(f'邮箱 IMAP 连接失败：{type(exc).__name__}')
        page_loaded_at = str(int(time.time() * 1000))
        html = decode_login_html(page.text)
        form = LoginFormParser(html)
        data = {key: value for key, value in form.fields.items() if value}
        data.update({'email': email, 'passwd': password})
        if form.csrf:
            session.headers['X-CSRF-TOKEN'] = form.csrf
        if 'buildLoginRequest' in html:
            data.update({
                'host': urlsplit(url).netloc,
                'phase': 'password',
                'pageLoadedAt': page_loaded_at,
                'remember_me': 'on',
            })
        captcha_solved = False
        if re.search(r'initGeetest4|captchaId|captcha_id', html):
            data.update(solve_captcha(html))
            captcha_solved = True
        result = submit_login(session, url, data)
        if (
            not response_ok(result)
            and captcha_required(result)
            and not captcha_solved
            and result.get('phase') not in ('email_code', 'totp')
        ):
            data.update(solve_captcha(html))
            result = submit_login(session, url, data)
        if not response_ok(result):
            if result.get('phase') == 'email_code':
                if not email_code and mailbox is not None:
                    print('等待邮箱验证码…')
                    email_code = mailbox.wait_for_code()
                if not email_code:
                    raise LoginError(
                        '站点要求邮箱验证码（已发送到账号邮箱），但未能自动读取；'
                        '请配置 Secrets.IMAP_PASSWORD，或改用有效 Cookie'
                    )
                result = submit_login(session, url, {
                    'host': urlsplit(url).netloc,
                    'phase': 'email_code',
                    'email_code': email_code,
                })
                if not response_ok(result):
                    raise LoginError(login_error_message(result, email, password))
                return session
            if result.get('phase') == 'totp':
                raise LoginError('站点要求两步验证码，无法自动登录；请改用有效 Cookie')
            raise LoginError(login_error_message(result, email, password))
        return session
    except BaseException:
        session.close()
        raise
    finally:
        if mailbox is not None:
            mailbox.close()


def sign_with_credentials(url, email, password, order=1, email_code=None):
    """用账号密码登录后签到，返回 (success, content, stats, renewed_cookie)。"""
    empty = extract_checkin_stats({}, '')
    try:
        session = login_with_credentials(url, email, password, email_code, order)
    except LoginError as exc:
        return False, f'账号密码登录失败：{exc}', empty, None
    except Exception as exc:
        return False, f'账号密码登录失败：{describe_error(exc)}', empty, None
    try:
        renewed_cookie = session_cookie_header(session)
        success, content, stats, _ = attempt_checkin(session, url)
        if success:
            collect_account_traffic(session, url, order, stats)
            content = f'Cookie 已自动续期，{content}'
        else:
            content = f'重新登录后{content}'
        return success, content, stats, renewed_cookie if renewed_cookie else None
    except Exception as exc:
        return False, f'续期后签到失败：{describe_error(exc)}', empty, None
    finally:
        session.close()


def report_account(order, success, content, stats, renewed_cookie):
    stats['status'] = content
    checkin_days = stats['checkin_days']
    days_detail = f'{checkin_days} 天' if checkin_days is not None else '站点未提供'
    detail = (
        f'累计签到 {days_detail}，'
        f'本次获得 {format_traffic(stats["reward"])}，'
        f'当前剩余 {format_traffic(stats["remaining"])}'
        + (f' / {format_traffic(stats["quota"])}' if stats['quota'] is not None else '')
    )
    print(f'账号 {order}：{content}；{detail}')
    notify(f'账号 {order}：{content}；{detail}')
    return success, stats, renewed_cookie


def sign(order, url, account):
    """按账号签到：Cookie 可用则直接用，失效则用账号密码续期。"""
    cookie = account.get('cookie')
    if cookie:
        success, content, stats, expired = sign_with_cookie(url, cookie, order)
        if success:
            return report_account(order, success, content, stats, None)
        if not account.get('email'):
            content += '；未配置 EMAIL / PASSWORD，无法自动续期'
            return report_account(order, False, content, stats, None)
        print(f'账号 {order}：{content}，改用账号密码自动续期')
    else:
        print(f'账号 {order}：未提供 Cookie，直接用账号密码登录续期')
    success, content, stats, renewed_cookie = sign_with_credentials(
        url, account['email'], account['password'], order, provided_email_code(order),
    )
    return report_account(order, success, content, stats, renewed_cookie)


def report_summary(results):
    successes = sum(success for success, _ in results)
    lines = [
        f'已签到账号：{successes}/{len(results)}（成功或今日已签到）',
        '运行摘要：',
        '| 账号 | 签到状态 | 累计签到天数 | 本次签到流量 | 当前剩余流量 |',
        '| --- | --- | ---: | ---: | ---: |',
    ]
    for order, (success, stats) in enumerate(results, start=1):
        status = stats.get('status', '已签到' if success else '失败')
        days = stats['checkin_days']
        days_display = f'{days} 天' if days is not None else '站点未提供'
        remaining = format_traffic(stats['remaining'])
        if stats['quota'] is not None:
            remaining += f' / {format_traffic(stats["quota"])}'
        lines.append(
            f'| 账号 {order} | {status} | '
            f'{days_display} | '
            f'{format_traffic(stats["reward"])} | {remaining} |'
        )
    report = '\n'.join(lines)
    print(report)
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as summary_file:
            summary_file.write(report + '\n')
    return successes


def merged_cookie_secret(accounts, renewed):
    """按账号顺序合并旧 Cookie 与续期后的 Cookie；有账号缺失时返回 None。"""
    lines = []
    for order, account in enumerate(accounts, start=1):
        cookie = renewed.get(order) or account.get('cookie')
        if not cookie:
            return None
        lines.append(cookie)
    return '\n'.join(lines)


def set_github_secret(token, repository, name, value):
    """用 gh CLI 写回 Actions secret，避免依赖 libsodium 加密实现。"""
    env = dict(os.environ, GH_TOKEN=token)
    completed = subprocess.run(
        ['gh', 'secret', 'set', name, '--repo', repository],
        input=value, capture_output=True, text=True, env=env, timeout=TIMEOUT * 2,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or '').strip().splitlines()
        raise RuntimeError(detail[0][:200] if detail else f'gh 退出码 {completed.returncode}')


def persist_renewed_cookies(accounts, renewed):
    """把续期后的 Cookie 写回 Secrets.COOKIE，让下一次运行无需重新登录。"""
    if not renewed:
        return False
    secret_value = merged_cookie_secret(accounts, renewed)
    token = os.environ.get('GH_PAT', '').strip()
    repository = os.environ.get('GITHUB_REPOSITORY', '').strip()
    if secret_value is None:
        print('Cookie 写回跳过：仍有账号未取得有效 Cookie，请手动检查 Secrets.COOKIE')
        return False
    if not token or not repository:
        print(
            f'本次已续期 {len(renewed)} 个账号的 Cookie；'
            '未配置 GH_PAT（或不在 GitHub Actions 中运行），无法写回 Secrets.COOKIE，'
            '下次运行会重新登录续期'
        )
        return False
    try:
        set_github_secret(token, repository, 'COOKIE', secret_value)
    except Exception as exc:
        print(f'Secrets.COOKIE 写回失败：{exc}，本次续期仅在本次运行有效')
        return False
    print(f'已把 {len(renewed)} 个账号的续期 Cookie 写回 Secrets.COOKIE')
    return True


def main():
    try:
        url, accounts = load_config()
    except ValueError as exc:
        print(f'配置错误：{exc}')
        return 1
    results = []
    renewed = {}
    for order, account in enumerate(accounts, start=1):
        success, stats, renewed_cookie = sign(order, url, account)
        results.append((success, stats))
        if renewed_cookie:
            renewed[order] = renewed_cookie
    successes = report_summary(results)
    persist_renewed_cookies(accounts, renewed)
    return 0 if successes == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
