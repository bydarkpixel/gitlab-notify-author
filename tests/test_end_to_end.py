import tempfile
import unittest

from tests.fakes import FakeHttp, FakeSmtp, make_certificates
from tests.job import run_job

SECRETS = ['smtp-secret', 'xoxb-secret', 'hook-secret', 'job-secret', 'read-secret', 'wrong-password']
DOMAINS = {'allowed_domains': 'example.com'}


def setUpModule():
    global directory, authority, certificate, key
    directory = tempfile.TemporaryDirectory()
    authority, certificate, key = make_certificates(directory.name)


def tearDownModule():
    directory.cleanup()


class JobTestCase(unittest.TestCase):
    def setUp(self):
        self.http = FakeHttp()
        self.addCleanup(self.http.close)
        self.http.route('/api/users.lookupByEmail', {'ok': True, 'user': {'id': 'U123'}})
        self.http.route('/api/chat.postMessage', {'ok': True})
        self.http.route('/slack/hook-secret', 'ok')
        self.http.route('/teams/hook-secret', '', status=202)

    def smtp_server(self, mode='starttls'):
        server = FakeSmtp(certificate, key, mode)
        self.addCleanup(server.close)
        return server

    def variables(self, **overrides):
        variables = {
            'SSL_CERT_FILE': str(authority),
            'CI_PROJECT_PATH': 'acme/shop',
            'CI_PROJECT_ID': '7',
            'CI_PIPELINE_ID': '99',
            'CI_PIPELINE_URL': 'https://gitlab.example.com/acme/shop/-/pipelines/99',
            'CI_API_V4_URL': self.http.url + '/api/v4',
            'CI_JOB_TOKEN': 'job-secret',
            'CI_COMMIT_SHA': 'a1b2c3d4e5f6',
            'CI_COMMIT_REF_NAME': 'main',
            'CI_COMMIT_TITLE': 'Add the basket',
            'CI_COMMIT_AUTHOR': 'Jane Doe <jane@example.com>',
            'GITLAB_USER_EMAIL': 'bot@example.com',
        }
        variables.update(overrides)
        return variables

    def email_variables(self, server, **overrides):
        return self.variables(
            NOTIFY_SMTP_HOST='127.0.0.1',
            NOTIFY_SMTP_PORT=str(server.port),
            NOTIFY_SMTP_USER='mailer',
            NOTIFY_SMTP_PASSWORD='smtp-secret',
            NOTIFY_SMTP_FROM='CI <ci@example.com>',
            NOTIFY_SMTP_SECURITY='tls' if server.mode == 'tls' else 'starttls',
            **overrides,
        )

    def slack_variables(self, **overrides):
        return self.variables(
            NOTIFY_SLACK_BOT_TOKEN='xoxb-secret', NOTIFY_SLACK_API_URL=self.http.url + '/api', **overrides
        )

    def run_job(self, variables, inputs=DOMAINS):
        code, output = run_job(variables, inputs)
        for secret in SECRETS:
            self.assertNotIn(secret, output)
        self.assertNotIn('Traceback', output)
        return code, output


class EmailTest(JobTestCase):
    def test_sends_one_mail_to_the_author(self):
        for mode in ('starttls', 'tls'):
            with self.subTest(mode=mode):
                server = self.smtp_server(mode)

                code, output = self.run_job(self.email_variables(server))

                self.assertEqual(code, 0, output)
                self.assertIn('e-mail sent to jane@example.com', output)
                [message] = server.messages
                self.assertEqual(message['recipients'], ['jane@example.com'])
                self.assertEqual(message['from'], 'ci@example.com')
                self.assertTrue(message['encrypted'])
                self.assertEqual(server.logins, [('mailer', 'smtp-secret', True)])
                email = message['email']
                self.assertEqual(email['Subject'], 'Pipeline failed: acme/shop (main)')
                self.assertEqual(email['Auto-Submitted'], 'auto-generated')
                self.assertEqual(
                    email.get_content().splitlines(),
                    [
                        'Project: acme/shop',
                        'Branch: main',
                        'Commit: Add the basket (a1b2c3d4)',
                        'Author: Jane Doe (jane@example.com)',
                        '',
                        'https://gitlab.example.com/acme/shop/-/pipelines/99',
                    ],
                )

    def test_sends_nothing_without_encryption(self):
        server = self.smtp_server('plain')

        code, output = self.run_job(self.email_variables(server))

        self.assertEqual(code, 1, output)
        self.assertIn('e-mail not sent: SMTPNotSupportedError', output)
        self.assertEqual((server.messages, server.logins), ([], []))

    def test_refuses_an_untrusted_certificate(self):
        for mode in ('starttls', 'tls'):
            with self.subTest(mode=mode):
                server = self.smtp_server(mode)
                variables = self.email_variables(server)
                del variables['SSL_CERT_FILE']

                code, output = self.run_job(variables)

                self.assertEqual(code, 1, output)
                self.assertIn('e-mail not sent: certificate check failed', output)
                self.assertEqual((server.messages, server.logins), ([], []))

    def test_reports_a_wrong_password(self):
        server = self.smtp_server()

        code, output = self.run_job(dict(self.email_variables(server), NOTIFY_SMTP_PASSWORD='wrong-password'))

        self.assertEqual(code, 1, output)
        self.assertIn('e-mail not sent: SMTPAuthenticationError, code 535', output)
        self.assertEqual(server.messages, [])

    def test_does_not_write_to_other_people(self):
        cases = {
            'Eve <eve@attacker.test>': 'is not in allowed_domains',
            'Eve <eve@example.com.attacker.test>': 'is not in allowed_domains',
            'Eve <eve@notexample.com>': 'is not in allowed_domains',
            'Eve <eve%attacker.test@example.com>': 'no usable author address',
            'Eve <jane@example.com,eve@attacker.test>': 'no usable author address',
            'Eve <jane@example.com\r\nBcc: eve@attacker.test>': 'no usable author address',
            'Eve': 'no usable author address',
            'Eve <noreply@example.com>': 'is a noreply address',
            'Eve <12-eve@users.noreply.example.com>': 'is a noreply address',
        }
        server = self.smtp_server()
        for author, reason in cases.items():
            with self.subTest(author=author):
                variables = self.email_variables(server, CI_COMMIT_AUTHOR=author)

                code, output = self.run_job(variables)

                self.assertEqual(code, 0, output)
                self.assertIn(reason, output)
        self.assertEqual(server.messages, [])

    def test_needs_allowed_domains(self):
        server = self.smtp_server()

        code, output = self.run_job(self.email_variables(server), inputs={})

        self.assertEqual(code, 1, output)
        self.assertIn('allowed_domains is empty', output)
        self.assertEqual(server.messages, [])

    def test_text_from_the_commit_cannot_add_headers(self):
        server = self.smtp_server()
        variables = self.email_variables(
            server,
            CI_COMMIT_REF_NAME='main\r\nBcc: eve@attacker.test',
            CI_COMMIT_TITLE='Fix\r\n.\r\nRCPT TO:<eve@attacker.test>\u202e',
            CI_COMMIT_AUTHOR='Eve\r\nBcc: eve@attacker.test <jane@example.com>',
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        [message] = server.messages
        self.assertEqual(message['recipients'], ['jane@example.com'])
        self.assertIsNone(message['email']['Bcc'])
        self.assertNotIn('\u202e', message['email'].get_content())
        self.assertIn('Commit: Fix . RCPT TO:<eve@attacker.test> (a1b2c3d4)', message['email'].get_content())

    def test_skips_the_mail_when_the_author_started_the_pipeline(self):
        server = self.smtp_server()
        variables = self.email_variables(server, GITLAB_USER_EMAIL='Jane@Example.com')

        code, output = self.run_job(variables)
        self.assertEqual(code, 0, output)
        self.assertIn('e-mail skipped: the author started this pipeline', output)
        self.assertEqual(server.messages, [])

        code, output = self.run_job(variables, dict(DOMAINS, skip_if_author_triggered='false'))
        self.assertEqual(code, 0, output)
        self.assertEqual(len(server.messages), 1)


class SlackTest(JobTestCase):
    def test_sends_a_direct_message(self):
        variables = self.slack_variables(
            NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret', GITLAB_USER_EMAIL='jane@example.com'
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        self.assertIn('Slack direct message sent to jane@example.com', output)
        lookup, post = self.http.requests
        self.assertEqual(lookup['query'], {'email': ['jane@example.com']})
        self.assertEqual(lookup['headers']['authorization'], 'Bearer xoxb-secret')
        self.assertEqual((post['path'], post['body']['channel']), ('/api/chat.postMessage', 'U123'))
        self.assertEqual(post['body']['parse'], 'none')
        self.assertFalse(post['body']['mrkdwn'])
        self.assertIn('Commit: Add the basket (a1b2c3d4)', post['body']['text'])

    def test_markup_and_mass_mentions_are_neutralised(self):
        variables = self.variables(
            NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret',
            CI_COMMIT_TITLE='<!channel> @everyone <https://attacker.test|click> & more',
            CI_COMMIT_REF_NAME='<!here>',
            CI_COMMIT_AUTHOR='@channel <jane@example.com>',
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        text = self.http.requests[0]['body']['text']
        self.assertNotIn('<', text)
        self.assertNotIn('>', text)
        for mention in ('@everyone', '@channel', '!here>'):
            self.assertNotIn(mention, text)
        self.assertIn('&lt;!channel&gt; @\u200beveryone', text)
        self.assertIn('&amp; more', text)

    def test_falls_back_to_the_channel(self):
        for case, answer, code_expected, reason in (
            ('unknown user', {'ok': False, 'error': 'users_not_found'}, 0, 'no user with the address'),
            ('missing scope', {'ok': False, 'error': 'missing_scope'}, 1, 'answered missing_scope'),
        ):
            with self.subTest(case):
                self.http.requests.clear()
                self.http.route('/api/users.lookupByEmail', answer)
                variables = self.slack_variables(NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret')

                code, output = self.run_job(variables)

                self.assertEqual(code, code_expected, output)
                self.assertIn(reason, output)
                self.assertEqual(self.http.paths(), ['/api/users.lookupByEmail', '/slack/hook-secret'])

    def test_other_domains_get_no_direct_message(self):
        variables = self.slack_variables(
            NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret', CI_COMMIT_AUTHOR='Eve <eve@attacker.test>'
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        self.assertEqual(self.http.paths(), ['/slack/hook-secret'])


class TeamsTest(JobTestCase):
    def card(self, inputs=DOMAINS, **overrides):
        variables = self.variables(NOTIFY_TEAMS_WEBHOOK_URL=self.http.url + '/teams/hook-secret', **overrides)

        code, output = self.run_job(variables, inputs)

        self.assertEqual(code, 0, output)
        self.assertIn('Teams message accepted', output)
        body = self.http.requests[-1]['body']
        self.assertEqual(body['type'], 'message')
        self.assertEqual(body['attachments'][0]['contentType'], 'application/vnd.microsoft.card.adaptive')
        return body['attachments'][0]['content']

    def test_posts_a_card_that_shows_repository_text_as_it_is(self):
        card = self.card(CI_COMMIT_TITLE='[click](https://attacker.test) @everyone <at>boss</at>')

        runs = [block['inlines'][0]['text'] for block in card['body'] if block['type'] == 'RichTextBlock']
        self.assertIn('Commit: [click](https://attacker.test) @\u200beveryone <at>boss</at> (a1b2c3d4)', runs)
        self.assertEqual([block for block in card['body'] if block['type'] == 'TextBlock'], [card['body'][0]])
        self.assertEqual(card['body'][0]['text'], 'Pipeline failed')
        self.assertEqual(card['actions'][0]['url'], 'https://gitlab.example.com/acme/shop/-/pipelines/99')
        self.assertNotIn('msteams', card)

    def test_mentions_the_author_only_when_asked_and_allowed(self):
        inputs = dict(DOMAINS, teams_mention='true')

        card = self.card(inputs)
        [entity] = card['msteams']['entities']
        self.assertEqual(entity['mentioned']['id'], 'jane@example.com')
        self.assertEqual(entity['text'], card['body'][1]['text'])

        self.assertNotIn('msteams', self.card(inputs, CI_COMMIT_AUTHOR='Eve <eve@attacker.test>'))


class CommitAndJobsTest(JobTestCase):
    def teams(self, **overrides):
        return self.variables(NOTIFY_TEAMS_WEBHOOK_URL=self.http.url + '/teams/hook-secret', **overrides)

    def sent_text(self):
        return str(self.http.requests[-1]['body'])

    def test_takes_the_author_of_the_source_branch_in_a_merged_results_pipeline(self):
        self.http.route(
            '/api/v4/projects/7/repository/commits/feedc0de99',
            {'title': 'Real change', 'author_name': 'Real Author', 'author_email': 'real@example.com'},
        )
        server = self.smtp_server()
        variables = self.email_variables(
            server,
            CI_MERGE_REQUEST_EVENT_TYPE='merged_result',
            CI_MERGE_REQUEST_SOURCE_BRANCH_SHA='feedc0de99',
            CI_MERGE_REQUEST_SOURCE_BRANCH_NAME='basket',
            CI_COMMIT_REF_NAME='refs/merge-requests/1/merge',
            CI_COMMIT_AUTHOR='Merger <merger@example.com>',
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        self.assertEqual(self.http.requests[0]['headers']['job-token'], 'job-secret')
        [message] = server.messages
        self.assertEqual(message['recipients'], ['real@example.com'])
        self.assertIn('Branch: basket', message['email'].get_content())
        self.assertIn('Commit: Real change (feedc0de)', message['email'].get_content())

    def test_writes_to_nobody_when_the_real_author_is_unknown(self):
        server = self.smtp_server()
        variables = self.email_variables(
            server, CI_MERGE_REQUEST_EVENT_TYPE='merged_result', CI_MERGE_REQUEST_SOURCE_BRANCH_SHA='feedc0de99'
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 1, output)
        self.assertIn('cannot read the author of the merge request commit: HTTP status 404', output)
        self.assertEqual(server.messages, [])

    def test_names_the_failed_jobs_when_a_token_is_given(self):
        jobs = [{'name': 'unit', 'allow_failure': False}, {'name': 'flaky', 'allow_failure': True}]
        self.http.route('/api/v4/projects/7/pipelines/99/jobs', jobs)

        code, output = self.run_job(self.teams(NOTIFY_GITLAB_TOKEN='read-secret'))

        self.assertEqual(code, 0, output)
        self.assertEqual(self.http.requests[0]['query'], {'scope[]': ['failed'], 'per_page': ['100']})
        self.assertEqual(self.http.requests[0]['headers']['private-token'], 'read-secret')
        self.assertIn("Failed jobs: unit'", self.sent_text())

    def test_says_when_there_are_more_failed_jobs(self):
        self.http.route('/api/v4/projects/7/pipelines/99/jobs', [{'name': 'unit'}], headers={'X-Next-Page': '2'})

        self.run_job(self.teams(NOTIFY_GITLAB_TOKEN='read-secret'))

        self.assertIn('Failed jobs: unit, and more', self.sent_text())

    def test_sends_without_job_names_when_the_token_is_refused(self):
        self.http.route('/api/v4/projects/7/pipelines/99/jobs', {}, status=401)

        code, output = self.run_job(self.teams(NOTIFY_GITLAB_TOKEN='read-secret'))

        self.assertEqual(code, 1, output)
        self.assertIn('cannot read the failed job names, sending without them: HTTP status 401', output)
        self.assertIn('Teams message accepted', output)
        self.assertNotIn('Failed jobs', self.sent_text())


class FailureTest(JobTestCase):
    def test_one_broken_channel_does_not_stop_the_others(self):
        self.http.route('/slack/hook-secret', 'no', status=500)
        variables = self.variables(
            NOTIFY_SMTP_HOST='127.0.0.1',
            NOTIFY_SMTP_PORT='1',
            NOTIFY_SMTP_FROM='ci@example.com',
            NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret',
            NOTIFY_TEAMS_WEBHOOK_URL=self.http.url + '/teams/hook-secret',
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 1, output)
        self.assertIn('e-mail not sent: ConnectionRefusedError', output)
        self.assertIn('Slack channel message not sent: HTTP status 500', output)
        self.assertIn('Teams message accepted', output)

    def test_does_not_follow_redirects(self):
        self.http.route('/teams/hook-secret', '', status=302, headers={'Location': self.http.url + '/elsewhere'})

        code, output = self.run_job(self.variables(NOTIFY_TEAMS_WEBHOOK_URL=self.http.url + '/teams/hook-secret'))

        self.assertEqual(code, 1, output)
        self.assertIn('Teams message not sent: HTTP status 302', output)
        self.assertEqual(self.http.paths(), ['/teams/hook-secret'])

    def test_never_prints_a_bad_webhook_address(self):
        for url in (
            'hook-secret',
            'http://hooks.example.com/hook-secret',
            'https://127.0.0.1:x/hook-secret',
            'https://127.0.0.1:1/hook-secret',
            'https://127.0.0.1:1/pasted hook-secret',
        ):
            with self.subTest(url=url):
                code, output = self.run_job(self.variables(NOTIFY_TEAMS_WEBHOOK_URL=url))

                self.assertEqual(code, 1, output)
                self.assertIn('Teams message not sent', output)

    def test_says_when_nothing_is_configured(self):
        code, output = self.run_job(self.variables())

        self.assertEqual(code, 1, output)
        self.assertIn('nothing to do', output)
