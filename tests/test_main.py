import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import requests
import main
import imap_code


def make_response(json_data=None, text='', status_code=200, url='https://example.com/user/checkin'):
    response = MagicMock()
    response.status_code = status_code
    response.url = url
    response.text = text
    if json_data is None:
        response.json.side_effect = ValueError('no json')
    else:
        response.json.return_value = json_data
    return response


def make_session():
    session = MagicMock()
    session.__enter__.return_value = session
    return session


def empty_stats():
    return main.extract_checkin_stats({}, '')


class ConfigTests(unittest.TestCase):
    def test_cookie_config_and_trailing_slash(self):
        with patch.dict(os.environ, {'URL': 'https://example.com/', 'COOKIE': 'sid=one\nsid=two'}, clear=True):
            self.assertEqual(main.load_config(), ('https://example.com', [
                {'cookie': 'sid=one', 'email': None, 'password': None},
                {'cookie': 'sid=two', 'email': None, 'password': None},
            ]))

    def test_credentials_config_allows_trailing_newline(self):
        env = {'URL': 'https://example.com', 'EMAIL': 'a@example.com\nb@example.com\n', 'PASSWORD': 'p1\np2'}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(main.load_config(), ('https://example.com', [
                {'cookie': None, 'email': 'a@example.com', 'password': 'p1'},
                {'cookie': None, 'email': 'b@example.com', 'password': 'p2'},
            ]))

    def test_cookie_and_credentials_are_paired_by_order(self):
        env = {
            'URL': 'https://example.com',
            'COOKIE': 'uid=1; key=a',
            'EMAIL': 'a@example.com',
            'PASSWORD': 'p1',
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(main.load_config()[1], [
                {'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1'},
            ])

    def test_partial_cookie_config_pairs_missing_lines_with_credentials(self):
        env = {
            'URL': 'https://example.com',
            'COOKIE': 'uid=1; key=a',
            'EMAIL': 'a@example.com\nb@example.com',
            'PASSWORD': 'p1\np2',
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(main.load_config()[1], [
                {'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1'},
                {'cookie': None, 'email': 'b@example.com', 'password': 'p2'},
            ])

    def test_cookie_placeholder_line_is_treated_as_missing(self):
        env = {
            'URL': 'https://example.com',
            'COOKIE': 'uid=1; key=a\n',
            'EMAIL': 'a@example.com\nb@example.com',
            'PASSWORD': 'p1\np2',
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(main.load_config()[1][1]['cookie'])

    def test_invalid_config_fails_before_network(self):
        invalid = (
            {},
            {'URL': 'invalid', 'COOKIE': 'sid=test'},
            {'URL': 'https://example.com'},
            {'URL': 'https://example.com', 'COOKIE': 'sid=one\n\nsid=two'},
            {'URL': 'https://example.com', 'COOKIE': 'invalid'},
            {'URL': 'https://example.com', 'EMAIL': 'a@example.com'},
            {'URL': 'https://example.com', 'EMAIL': 'a@example.com\nb@example.com', 'PASSWORD': 'p1'},
            {'URL': 'https://example.com', 'EMAIL': 'a@example.com\n\nb@example.com', 'PASSWORD': 'p1\np2'},
            {
                'URL': 'https://example.com',
                'COOKIE': 'uid=1\nuid=2\nuid=3',
                'EMAIL': 'a@example.com\nb@example.com',
                'PASSWORD': 'p1\np2',
            },
        )
        for env in invalid:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(main.main(), 1)


class CookieCheckinTests(unittest.TestCase):
    def test_cookie_checkin_results(self):
        for result, expected, expired in (
            ({'ret': 1}, True, False),
            ({'ret': 0, 'msg': '您今天已经签到过了'}, True, False),
            ({'ret': 0, 'msg': '未登录'}, False, True),
        ):
            with self.subTest(result=result):
                session = make_session()
                session.post.return_value = make_response(result)
                with patch.object(main, 'create_cookie_session', return_value=session), \
                        patch.object(main, 'notify'):
                    success, content, _, is_expired = main.sign_with_cookie('https://example.com', 'sid=test', 1)
                self.assertEqual(success, expected)
                self.assertEqual(is_expired, expired)
                if expired:
                    self.assertIn('登录状态已失效', content)
                self.assertEqual(session.headers.update.call_args.args[0]['Cookie'], 'sid=test')
                self.assertEqual(session.post.call_args.args[0], 'https://example.com/user/checkin')

    def test_login_redirect_marks_cookie_expired(self):
        session = make_session()
        session.post.return_value = make_response(
            {'ret': 0, 'msg': '登录'}, url='https://example.com/auth/login',
        )
        with patch.object(main, 'create_cookie_session', return_value=session):
            success, content, _, expired = main.sign_with_cookie('https://example.com', 'sid=test', 1)
        self.assertFalse(success)
        self.assertTrue(expired)
        self.assertIn('失效', content)

    def test_unexpected_html_response_marks_cookie_expired(self):
        session = make_session()
        session.post.return_value = make_response(None, text='<html>login</html>')
        with patch.object(main, 'create_cookie_session', return_value=session):
            success, _, _, expired = main.sign_with_cookie(1, 'https://example.com', 'sid=test')
        self.assertFalse(success)
        self.assertTrue(expired)

    def test_cookie_request_timeout_fails_without_renewal(self):
        session = make_session()
        session.post.side_effect = requests.Timeout()
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'notify'):
            success, _, _, expired = main.sign_with_cookie('https://example.com', 'sid=test', 1)
        self.assertFalse(success)
        self.assertFalse(expired)

    def test_already_checked_in_is_identified_in_run_summary(self):
        session = make_session()
        session.post.return_value = make_response({'ret': 0, 'msg': '您今天已经签到过了'})
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'notify'):
            success, content, stats, _ = main.sign_with_cookie('https://example.com', 'sid=test', 1)
        self.assertTrue(success)
        self.assertEqual(content, '今日已签到')
        self.assertEqual(stats['reward'], None)


class CredentialRenewalTests(unittest.TestCase):
    def test_expired_cookie_is_renewed_with_credentials(self):
        stats = empty_stats()
        with patch.object(main, 'sign_with_cookie', return_value=(False, '登录状态已失效', stats, True)), \
                patch.object(main, 'sign_with_credentials', return_value=(True, 'Cookie 已自动续期，签到成功', stats, 'uid=2; key=b')) as renew, \
                patch.object(main, 'notify'):
            success, _, renewed = main.sign(1, 'https://example.com', {
                'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1',
            })
        self.assertTrue(success)
        self.assertEqual(renewed, 'uid=2; key=b')
        renew.assert_called_once_with('https://example.com', 'a@example.com', 'p1', 1, None)

    def test_valid_cookie_skips_credentials(self):
        with patch.object(main, 'sign_with_cookie', return_value=(True, '签到成功', empty_stats(), False)), \
                patch.object(main, 'sign_with_credentials') as renew, \
                patch.object(main, 'notify'):
            success, _, renewed = main.sign(1, 'https://example.com', {
                'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1',
            })
        self.assertTrue(success)
        self.assertIsNone(renewed)
        renew.assert_not_called()

    def test_expired_cookie_without_credentials_reports_missing_config(self):
        with patch.object(main, 'sign_with_cookie', return_value=(False, '登录状态已失效', empty_stats(), True)), \
                patch.object(main, 'sign_with_credentials') as renew, \
                patch.object(main, 'notify'):
            success, stats, renewed = main.sign(1, 'https://example.com', {
                'cookie': 'uid=1; key=a', 'email': None, 'password': None,
            })
        self.assertFalse(success)
        self.assertIsNone(renewed)
        self.assertIn('无法自动续期', stats['status'])
        renew.assert_not_called()

    def test_missing_cookie_goes_straight_to_credentials(self):
        with patch.object(main, 'sign_with_cookie') as cookie_sign, \
                patch.object(main, 'sign_with_credentials', return_value=(True, 'Cookie 已自动续期，签到成功', empty_stats(), 'uid=2; key=b')), \
                patch.object(main, 'notify'):
            success, _, renewed = main.sign(1, 'https://example.com', {
                'cookie': None, 'email': 'a@example.com', 'password': 'p1',
            })
        self.assertTrue(success)
        self.assertEqual(renewed, 'uid=2; key=b')
        cookie_sign.assert_not_called()

    def test_login_submits_hidden_fields_and_panel_extras(self):
        session = make_session()
        session.get.return_value = make_response(text='''
            <input type="hidden" name="remember_me" value="0">
            <meta name="csrf-token" content="token-123">
            <script>function buildLoginRequest() {}</script>
        ''')
        session.post.return_value = make_response({'ret': 1, 'msg': '登录成功'})
        with patch.object(main, 'create_cookie_session', return_value=session):
            self.assertIs(main.login_with_credentials('https://example.com', 'a@example.com', 'p1'), session)
        submitted = session.post.call_args.kwargs['data']
        self.assertEqual(submitted['email'], 'a@example.com')
        self.assertEqual(submitted['passwd'], 'p1')
        self.assertEqual(submitted['remember_me'], 'on')
        self.assertEqual(submitted['phase'], 'password')
        self.assertEqual(submitted['host'], 'example.com')
        self.assertIn('pageLoadedAt', submitted)
        self.assertEqual(session.headers.update.call_args.args[0]['origin'], 'https://example.com')
        session.close.assert_not_called()

    def test_login_failure_hides_credentials(self):
        session = make_session()
        session.get.return_value = make_response(text='<form></form>')
        session.post.return_value = make_response(
            {'ret': 0, 'msg': '邮箱 a@example.com 或密码 p1 错误'},
        )
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch('builtins.print') as printed:
            success, content, _, renewed = main.sign_with_credentials(
                'https://example.com', 'a@example.com', 'p1',
            )
        self.assertFalse(success)
        self.assertIsNone(renewed)
        self.assertNotIn('a@example.com', content)
        self.assertNotIn('p1', content)
        self.assertIn('[已隐藏]', content)
        session.close.assert_called_once()
        self.assertTrue(all('a@example.com' not in str(call) for call in printed.call_args_list))

    def test_captcha_is_solved_before_login_when_page_configures_geetest(self):
        session = make_session()
        session.get.return_value = make_response(
            text='<script>initGeetest4({captchaId: "0123456789abcdef0123456789abcdef"})</script>'
        )
        session.post.return_value = make_response({'phase': 'authenticated', 'msg': '登录成功'})
        solved = {
            'captcha_result[lot_number]': 'lot',
            'captcha_result[captcha_output]': 'out',
            'captcha_result[pass_token]': 'pass',
            'captcha_result[gen_time]': '1',
        }
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'solve_captcha', return_value=solved) as solver:
            self.assertIs(main.login_with_credentials('https://example.com', 'a@example.com', 'p1'), session)
        submitted = session.post.call_args.kwargs['data']
        self.assertEqual(submitted['captcha_result[pass_token]'], 'pass')
        self.assertEqual(session.post.call_count, 1)
        solver.assert_called_once()

    def test_captcha_is_solved_after_server_asks_for_it(self):
        session = make_session()
        session.get.return_value = make_response(text='<form></form>')
        session.post.side_effect = [
            make_response({'phase': 'password', 'result': 'captcha_failed', 'msg': '请完成人机验证'}),
            make_response({'phase': 'authenticated', 'msg': '登录成功'}),
        ]
        solved = {
            'captcha_result[lot_number]': 'lot',
            'captcha_result[captcha_output]': 'out',
            'captcha_result[pass_token]': 'pass',
            'captcha_result[gen_time]': '1',
        }
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'solve_captcha', return_value=solved):
            self.assertIs(main.login_with_credentials('https://example.com', 'a@example.com', 'p1'), session)
        retried = session.post.call_args.kwargs['data']
        self.assertEqual(retried['captcha_result[pass_token]'], 'pass')
        self.assertEqual(session.post.call_count, 2)

    def test_missing_captcha_solver_is_reported(self):
        session = make_session()
        session.get.return_value = make_response(
            text='<script>captchaId = "0123456789abcdef0123456789abcdef"</script>'
        )
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'solve_captcha', side_effect=main.LoginError('验证码依赖缺失')), \
                patch('builtins.print'):
            success, content, _, renewed = main.sign_with_credentials(
                'https://example.com', 'a@example.com', 'p1',
            )
        self.assertFalse(success)
        self.assertIsNone(renewed)
        self.assertIn('验证码', content)
        session.close.assert_called_once()

    def test_email_code_phase_reports_actionable_error(self):
        session = make_session()
        session.get.return_value = make_response(text='<form></form>')
        session.post.return_value = make_response({
            'phase': 'email_code',
            'msg': '为保护账号安全，本次登录需要邮箱验证。',
        })
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch('builtins.print'):
            success, content, _, renewed = main.sign_with_credentials(
                'https://example.com', 'a@example.com', 'p1',
            )
        self.assertFalse(success)
        self.assertIsNone(renewed)
        self.assertIn('邮箱验证码', content)
        self.assertIn('Cookie', content)

    def test_login_error_message_strips_html(self):
        message = main.login_error_message(
            {'msg': '邮箱不存在<br><span class="tip">请检查</span>'}, '', '',
        )
        self.assertEqual(message, '邮箱不存在 请检查')

    def test_phase_authenticated_counts_as_login_success(self):
        self.assertTrue(main.response_ok({'phase': 'authenticated', 'msg': '登录成功'}))
        self.assertTrue(main.response_ok({'ret': 1, 'msg': '登录成功'}))
        self.assertFalse(main.response_ok({'phase': 'password', 'result': 'captcha_failed'}))

    def test_renewed_cookie_is_returned_after_successful_checkin(self):
        session = make_session()
        session.cookies.get_dict.return_value = {'uid': '7', 'key': 'k', 'email': 'a@example.com'}
        session.post.return_value = make_response({'ret': 1, 'msg': '获得了 128MB 流量'})
        session.get.return_value = make_response(text='<span>剩余流量 1 GB</span>')
        with patch.object(main, 'login_with_credentials', return_value=session), \
                patch.object(main, 'notify'):
            success, content, stats, renewed = main.sign_with_credentials(
                'https://example.com', 'a@example.com', 'p1',
            )
        self.assertTrue(success)
        self.assertEqual(renewed, 'uid=7; key=k; email=a@example.com')
        self.assertIn('已自动续期', content)
        self.assertEqual(stats['reward'], 128 * 1024 ** 2)
        session.close.assert_called_once()

    def test_cookie_header_falls_back_to_cookie_objects(self):
        session = make_session()
        del session.cookies.get_dict
        cookie = MagicMock()
        cookie.name = 'uid'
        cookie.value = '9'
        session.cookies.__iter__.return_value = iter([cookie])
        self.assertEqual(main.session_cookie_header(session), 'uid=9')


class WritebackTests(unittest.TestCase):
    def accounts(self):
        return [
            {'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1'},
            {'cookie': 'uid=2; key=b', 'email': 'b@example.com', 'password': 'p2'},
        ]

    def test_merged_secret_keeps_account_order(self):
        merged = main.merged_cookie_secret(self.accounts(), {2: 'uid=9; key=z'})
        self.assertEqual(merged, 'uid=1; key=a\nuid=9; key=z')

    def test_merged_secret_requires_every_account(self):
        accounts = self.accounts() + [{'cookie': None, 'email': 'c@example.com', 'password': 'p3'}]
        self.assertIsNone(main.merged_cookie_secret(accounts, {1: 'uid=9; key=z'}))

    def test_writeback_uses_gh_cli_with_pat(self):
        completed = MagicMock(returncode=0, stdout='', stderr='')
        env = {'GH_PAT': 'pat-token', 'GITHUB_REPOSITORY': 'TanCan1998/jichang_checkin'}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(main.subprocess, 'run', return_value=completed) as run:
            self.assertTrue(main.persist_renewed_cookies(self.accounts(), {2: 'uid=9; key=z'}))
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ['gh', 'secret', 'set', 'COOKIE'])
        self.assertIn('TanCan1998/jichang_checkin', command)
        self.assertEqual(run.call_args.kwargs['input'], 'uid=1; key=a\nuid=9; key=z')
        self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'pat-token')

    def test_writeback_skipped_without_pat(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(main.subprocess, 'run') as run:
            self.assertFalse(main.persist_renewed_cookies(self.accounts(), {2: 'uid=9; key=z'}))
        run.assert_not_called()

    def test_writeback_failure_is_not_fatal(self):
        completed = MagicMock(returncode=1, stdout='', stderr='HTTP 403: Resource not accessible')
        env = {'GH_PAT': 'pat-token', 'GITHUB_REPOSITORY': 'TanCan1998/jichang_checkin'}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(main.subprocess, 'run', return_value=completed):
            self.assertFalse(main.persist_renewed_cookies(self.accounts(), {2: 'uid=9; key=z'}))

    def test_writeback_skipped_when_nothing_renewed(self):
        env = {'GH_PAT': 'pat-token', 'GITHUB_REPOSITORY': 'TanCan1998/jichang_checkin'}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(main.subprocess, 'run') as run:
            self.assertFalse(main.persist_renewed_cookies(self.accounts(), {}))
        run.assert_not_called()


class FlowTests(unittest.TestCase):
    def test_all_accounts_attempted_and_failure_propagated(self):
        accounts = [
            {'cookie': 'sid=one', 'email': None, 'password': None},
            {'cookie': 'sid=two', 'email': None, 'password': None},
        ]
        with patch.object(main, 'load_config', return_value=('https://example.com', accounts)), \
                patch.object(main, 'sign', side_effect=[
                    (False, empty_stats(), None),
                    (True, empty_stats(), None),
                ]) as sign, patch.object(main, 'report_summary', return_value=1), \
                patch.object(main, 'persist_renewed_cookies') as persist:
            self.assertEqual(main.main(), 1)
        self.assertEqual(sign.call_count, 2)
        persist.assert_called_once_with(accounts, {})

    def test_renewed_cookies_are_persisted(self):
        accounts = [{'cookie': 'uid=1; key=a', 'email': 'a@example.com', 'password': 'p1'}]
        stats = empty_stats()
        with patch.object(main, 'load_config', return_value=('https://example.com', accounts)), \
                patch.object(main, 'sign', return_value=(True, stats, 'uid=2; key=b')), \
                patch.object(main, 'report_summary', return_value=1), \
                patch.object(main, 'persist_renewed_cookies') as persist:
            self.assertEqual(main.main(), 0)
        persist.assert_called_once_with(accounts, {1: 'uid=2; key=b'})


class SummaryTests(unittest.TestCase):
    def test_checkin_summary_extracts_reward_days_and_remaining_traffic(self):
        result = {
            'ret': 1,
            'msg': '签到成功，获得了 1 GB 流量',
            'data': {
                'checkin_days': 12,
                'transfer_enable': 10 * 1024 ** 3,
                'u': 2 * 1024 ** 3,
                'd': 3 * 1024 ** 3,
            },
        }
        stats = main.extract_checkin_stats(result, result['msg'])
        self.assertEqual(stats, {
            'checkin_days': 12,
            'reward': 1024 ** 3,
            'remaining': 5 * 1024 ** 3,
            'quota': 10 * 1024 ** 3,
        })

    def test_account_page_does_not_infer_exact_quota_from_rounded_usage(self):
        html = '''
            <span>过去用量 1 GB</span>
            <span>今日用量 512 MB</span>
            <span>剩余流量 2.5 GB</span>
        '''
        self.assertEqual(main.parse_account_page(html), {
            'remaining': int(2.5 * 1024 ** 3),
            'quota': None,
            'subscription_url': None,
        })

    def test_subscription_json_provides_exact_quota_and_remaining(self):
        response = MagicMock()
        response.text = '''
            <input id="universal-sub-link" value="https://example.com/sub/token">
            <span>过去用量 1 GB</span>
            <span>今日用量 512 MB</span>
            <span>剩余流量 2.5 GB</span>
        '''
        subscription_response = MagicMock()
        subscription_response.json.return_value = {
            'total_traffic': 10 * 1024 ** 3,
            'used_upload_traffic': 2 * 1024 ** 3,
            'used_download_traffic': 3 * 1024 ** 3,
        }
        session = MagicMock()
        session.get.side_effect = [response, subscription_response]

        self.assertEqual(main.fetch_account_traffic(session, 'https://example.com'), {
            'remaining': 5 * 1024 ** 3,
            'quota': 10 * 1024 ** 3,
        })
        self.assertEqual(
            session.get.call_args_list[1].args[0],
            'https://example.com/sub/token/json',
        )

    def test_subscription_link_to_other_origin_is_never_requested(self):
        response = MagicMock()
        response.text = '<input id="universal-sub-link" value="https://other.example/sub/token">'
        session = MagicMock()
        session.get.return_value = response

        self.assertEqual(main.fetch_account_traffic(session, 'https://example.com'), {
            'remaining': None,
            'quota': None,
        })
        session.get.assert_called_once_with('https://example.com/user', timeout=main.TIMEOUT)

    def test_checkin_message_parses_standard_sspanel_reward(self):
        stats = main.extract_checkin_stats(
            {'ret': 1, 'msg': '获得了 128MB 流量'},
            '获得了 128MB 流量',
        )
        self.assertEqual(stats['reward'], 128 * 1024 ** 2)

    def test_sign_with_cookie_combines_checkin_and_profile_data(self):
        session = make_session()
        session.post.return_value = make_response({'ret': 1, 'msg': '获得了 128MB 流量'})
        profile_response = MagicMock()
        profile_response.text = '<input id="universal-sub-link" value="https://example.com/sub/token">'
        subscription_response = MagicMock()
        subscription_response.json.return_value = {
            'total_traffic': 10 * 1024 ** 3,
            'used_upload_traffic': 2 * 1024 ** 3,
            'used_download_traffic': 3 * 1024 ** 3,
        }
        session.get.side_effect = [profile_response, subscription_response]
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main, 'notify'):
            success, _, stats, _ = main.sign_with_cookie('https://example.com', 'sid=test', 1)
        self.assertTrue(success)
        self.assertEqual(stats['reward'], 128 * 1024 ** 2)
        self.assertEqual(stats['remaining'], 5 * 1024 ** 3)
        self.assertEqual(stats['quota'], 10 * 1024 ** 3)
        self.assertEqual(
            session.get.call_args_list[0].args[0],
            'https://example.com/user',
        )
        self.assertEqual(
            session.get.call_args_list[1].args[0],
            'https://example.com/sub/token/json',
        )

    def test_run_summary_is_written_to_github_step_summary(self):
        stats = {
            'checkin_days': 12,
            'reward': 1024 ** 2,
            'remaining': 2 * 1024 ** 3,
            'quota': 10 * 1024 ** 3,
            'status': '今日已签到',
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_path = os.path.join(temp_dir, 'summary.md')
            with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': summary_path}):
                self.assertEqual(main.report_summary([(True, stats)]), 1)
            with open(summary_path, encoding='utf-8') as summary_file:
                content = summary_file.read()
        self.assertIn('1/1', content)
        self.assertIn('12 天', content)
        self.assertIn('今日已签到', content)
        self.assertIn('1 MB', content)
        self.assertIn('2 GB / 10 GB', content)


class GeetestSolverTests(unittest.TestCase):

    SECCODE = {
        'lot_number': 'lot', 'captcha_output': 'out',
        'pass_token': 'pass', 'gen_time': '1',
    }

    def make_client(self, kinds, fail_words=0):
        seccode = dict(self.SECCODE)

        class FakeGeetest:
            def __init__(self, **kwargs):
                self.kinds = list(kinds)
                self.fail_words = fail_words
                self.words = 0

            async def load(self):
                kind = self.kinds.pop(0) if self.kinds else 'icon'
                return {'captcha_type': kind}

            async def verify(self, data):
                if data['captcha_type'] != 'word':
                    raise AssertionError('unsupported type should not be verified')
                self.words += 1
                if self.words <= self.fail_words:
                    return {'status': 'success', 'data': {'result': 'fail'}}
                return {'status': 'success', 'data': {'result': 'success', 'seccode': seccode}}

        return types.SimpleNamespace(Geetest=FakeGeetest)

    def test_unsupported_types_are_reloaded_until_word(self):
        module = self.make_client(['icon', 'nine', 'word'])
        with patch.dict(sys.modules, {'wulu_geetest_bypass': module}), \
                patch.object(main, 'CAPTCHA_RELOAD_DELAY', 0):
            solved = main.solve_geetest('0123456789abcdef0123456789abcdef')
        self.assertEqual(solved['pass_token'], 'pass')

    def test_word_failure_is_retried_with_a_new_challenge(self):
        module = self.make_client(['word', 'word'], fail_words=1)
        with patch.dict(sys.modules, {'wulu_geetest_bypass': module}), \
                patch.object(main, 'CAPTCHA_RELOAD_DELAY', 0):
            solved = main.solve_geetest('0123456789abcdef0123456789abcdef')
        self.assertEqual(solved['gen_time'], '1')

    def test_only_unsupported_types_fails_with_type_list(self):
        module = self.make_client(['icon', 'nine'])
        with patch.dict(sys.modules, {'wulu_geetest_bypass': module}), \
                patch.object(main, 'CAPTCHA_RELOAD_DELAY', 0), \
                patch.object(main, 'MAX_CAPTCHA_LOADS', 3):
            with self.assertRaises(main.LoginError) as raised:
                main.solve_geetest('0123456789abcdef0123456789abcdef')
        self.assertIn('icon', str(raised.exception))
        self.assertIn('nine', str(raised.exception))

class ImapCodeTests(unittest.TestCase):

    def test_extract_code_prefers_context(self):
        self.assertEqual(
            imap_code.extract_code('您的验证码是 12345678，10 分钟内有效'),
            '12345678',
        )

    def test_extract_code_ignores_unrelated_long_numbers(self):
        self.assertIsNone(imap_code.extract_code('订单号 123456789012'))

    def test_settings_are_selected_per_account(self):
        first = 'one' + '@' + 'gmail.com'
        second = 'two' + '@' + 'gmail.com'
        env = {
            'IMAP_PASSWORD': 'app-one\napp-two',
            'IMAP_USER': first + '\n' + second,
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                imap_code.settings('fallback@example.com', 1),
                (first, 'app-one', 'imap.gmail.com', 993),
            )
            self.assertEqual(
                imap_code.settings('fallback@example.com', 2),
                (second, 'app-two', 'imap.gmail.com', 993),
            )

    def test_email_code_is_read_from_mailbox(self):
        session = make_session()
        session.get.return_value = make_response(text='<form></form>')
        session.post.side_effect = [
            make_response({'phase': 'email_code', 'msg': '请查收验证码'}),
            make_response({'phase': 'authenticated', 'msg': '登录成功'}),
        ]
        mailbox = MagicMock()
        mailbox.wait_for_code.return_value = '87654321'
        with patch.object(main, 'create_cookie_session', return_value=session), \
                patch.object(main.imap_code, 'prepare', return_value=mailbox), \
                patch.object(main, 'solve_captcha') as solver:
            self.assertIs(
                main.login_with_credentials(
                    'https://example.com', 'a@example.com', 'p1', order=1,
                ),
                session,
            )
        solver.assert_not_called()
        submitted = session.post.call_args.kwargs['data']
        self.assertEqual(submitted['email_code'], '87654321')
        mailbox.close.assert_called_once()

class NotificationTests(unittest.TestCase):
    def test_no_push_when_key_missing(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(main.requests, 'post') as post:
            main.notify('测试')
        post.assert_not_called()

    def test_notification_failure_does_not_raise(self):
        with patch.dict(os.environ, {'SCKEY': 'test'}), \
                patch.object(main.requests, 'post', side_effect=requests.Timeout()):
            main.notify('测试')


if __name__ == '__main__':
    unittest.main()
