import tempfile
import unittest

from tests.fakes import FakeHttp, FakeSmtp, make_certificates
from tests.job import run_job

SECRETS = [
    'expanded-secret',
    'smtp-secret',
    'xoxb-secret',
    'hook-secret',
    'job-secret',
    'read-secret',
    'wrong-password',
]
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
        self.commit()

    def commit(self, title='Add the basket', name='Jane Doe', email='jane@example.com', sha='a1b2c3d4e5f6'):
        answer = {'title': title, 'author_name': name, 'author_email': email}
        self.http.route('/api/v4/projects/7/repository/commits/' + sha, answer)

    def sent(self):
        """The requests to Slack and Teams, without those to GitLab."""
        return [request for request in self.http.requests if not request['path'].startswith('/api/v4/')]

    def sent_paths(self):
        return [request['path'] for request in self.sent()]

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
            'CI_COMMIT_REF_SLUG': 'main',
            # The runner has replaced "$NAME" in these texts: they must never be used.
            'CI_COMMIT_TITLE': 'Remove expanded-secret',
            'CI_COMMIT_AUTHOR': 'expanded-secret <expanded-secret@example.com>',
            'CI_MERGE_REQUEST_TITLE': 'Remove expanded-secret',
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
            'eve@attacker.test': 'is not in allowed_domains',
            'eve@example.com.attacker.test': 'is not in allowed_domains',
            'eve@notexample.com': 'is not in allowed_domains',
            'eve%attacker.test@example.com': 'no usable author address',
            'jane@example.com,eve@attacker.test': 'no usable author address',
            'jane@example.com\r\nBcc: eve@attacker.test': 'no usable author address',
            '': 'no usable author address',
            'noreply@example.com': 'is a noreply address',
            '12-eve@users.noreply.example.com': 'is a noreply address',
        }
        server = self.smtp_server()
        for address, reason in cases.items():
            with self.subTest(address=address):
                self.commit(name='Eve', email=address)

                code, output = self.run_job(self.email_variables(server))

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
        self.commit(
            title='Fix\r\n.\r\nRCPT TO:<eve@attacker.test>\u202e',
            name='Eve\r\nBcc: eve@attacker.test',
        )

        code, output = self.run_job(self.email_variables(server))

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
        lookup, post = self.sent()
        self.assertEqual(lookup['query'], {'email': ['jane@example.com']})
        self.assertEqual(lookup['headers']['authorization'], 'Bearer xoxb-secret')
        self.assertEqual((post['path'], post['body']['channel']), ('/api/chat.postMessage', 'U123'))
        self.assertEqual(post['body']['parse'], 'none')
        self.assertFalse(post['body']['mrkdwn'])
        self.assertIn('Commit: Add the basket (a1b2c3d4)', post['body']['text'])

    def test_markup_and_mass_mentions_are_neutralised(self):
        self.commit(title='<!channel> @everyone <https://attacker.test|click> & more', name='@channel')
        variables = self.variables(
            NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret',
            CI_COMMIT_REF_NAME='<!here>',
            CI_COMMIT_REF_SLUG='here',
        )

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        text = self.sent()[0]['body']['text']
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
                self.assertEqual(self.sent_paths(), ['/api/users.lookupByEmail', '/slack/hook-secret'])

    def test_other_domains_get_no_direct_message(self):
        self.commit(name='Eve', email='eve@attacker.test')
        variables = self.slack_variables(NOTIFY_SLACK_WEBHOOK_URL=self.http.url + '/slack/hook-secret')

        code, output = self.run_job(variables)

        self.assertEqual(code, 0, output)
        self.assertEqual(self.sent_paths(), ['/slack/hook-secret'])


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
        self.commit(title='[click](https://attacker.test) @everyone <at>boss</at>')

        card = self.card()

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

        self.commit(name='Eve', email='eve@attacker.test')
        self.assertNotIn('msteams', self.card(inputs))


class CommitAndJobsTest(JobTestCase):
    def teams(self, **overrides):
        return self.variables(NOTIFY_TEAMS_WEBHOOK_URL=self.http.url + '/teams/hook-secret', **overrides)

    def sent_text(self):
        return str(self.http.requests[-1]['body'])

    def test_takes_the_author_of_the_source_branch_in_a_merged_results_pipeline(self):
        self.commit('Real change', 'Real Author', 'real@example.com', sha='feedc0de99')
        server = self.smtp_server()
        variables = self.email_variables(
            server,
            CI_MERGE_REQUEST_EVENT_TYPE='merged_result',
            CI_MERGE_REQUEST_SOURCE_BRANCH_SHA='feedc0de99',
            CI_COMMIT_REF_NAME='basket',
            CI_COMMIT_REF_SLUG='basket',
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
        self.assertIn('cannot read the commit, so its author is unknown: HTTP status 404', output)
        self.assertEqual(server.messages, [])

    def test_never_sends_a_text_in_which_the_runner_replaced_a_variable(self):
        self.commit(title='Remove $DEPLOY_KEY', name='$DEPLOY_KEY')
        for name, slug in (
            ('fix-expanded-secret', 'fix-deploy-key'),
            ('fix-', 'fix-deploy-key'),
            ('a' * 63 + 'expanded-secret', 'a' * 63),
        ):
            with self.subTest(name=name):
                self.run_job(self.teams(CI_COMMIT_REF_NAME=name, CI_COMMIT_REF_SLUG=slug))

                self.assertNotIn('expanded-secret', self.sent_text())
                self.assertIn('Commit: Remove $DEPLOY_KEY (a1b2c3d4)', self.sent_text())
                self.assertIn('Branch: ' + slug + "'", self.sent_text())

    def test_sends_no_commit_text_when_the_commit_cannot_be_read(self):
        self.http.route('/api/v4/projects/7/repository/commits/a1b2c3d4e5f6', {}, status=404)

        code, output = self.run_job(self.teams())

        self.assertEqual(code, 1, output)
        self.assertIn('GitLab before 18.4 needs NOTIFY_GITLAB_TOKEN', output)
        self.assertNotIn('expanded-secret', self.sent_text())
        self.assertIn("Commit: a1b2c3d4'", self.sent_text())
        self.assertIn("Author: unknown'", self.sent_text())

    def test_shows_a_branch_name_with_other_characters(self):
        for name, slug in (('Feature/Basket_2', 'feature-basket-2'), ('-košík-', 'ko--k')):
            with self.subTest(name=name):
                self.run_job(self.teams(CI_COMMIT_REF_NAME=name, CI_COMMIT_REF_SLUG=slug))

                self.assertIn('Branch: ' + name + "'", self.sent_text())

    def test_reads_the_commit_with_the_other_token_on_an_old_gitlab(self):
        server = self.smtp_server()
        self.http.refuse_job_token = True

        code, output = self.run_job(self.email_variables(server, NOTIFY_GITLAB_TOKEN='read-secret'))

        self.assertIn('e-mail sent to jane@example.com', output)
        self.assertNotIn('cannot read the commit', output)

    def test_trusts_the_private_authority_of_gitlab(self):
        gitlab = FakeHttp(certificate, key)
        self.addCleanup(gitlab.close)
        gitlab.routes = self.http.routes
        variables = self.teams(CI_API_V4_URL=gitlab.url + '/api/v4')
        del variables['SSL_CERT_FILE']

        code, output = self.run_job(variables)
        self.assertIn('cannot read the commit, so its author is unknown: cannot connect: certificate check', output)

        code, output = self.run_job(dict(variables, CI_SERVER_TLS_CA_FILE=str(authority)))
        self.assertEqual(code, 0, output)
        self.assertIn('Author: Jane Doe', self.sent_text())

    def test_names_the_failed_jobs_when_a_token_is_given(self):
        jobs = [{'name': 'unit', 'allow_failure': False}, {'name': 'flaky', 'allow_failure': True}]
        self.http.route('/api/v4/projects/7/pipelines/99/jobs', jobs)

        code, output = self.run_job(self.teams(NOTIFY_GITLAB_TOKEN='read-secret'))

        self.assertEqual(code, 0, output)
        _, request = [request for request in self.http.requests if request['path'].startswith('/api/v4/')]
        self.assertEqual(request['query'], {'scope[]': ['failed'], 'per_page': ['100']})
        self.assertEqual(request['headers']['private-token'], 'read-secret')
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
        self.assertEqual(self.sent_paths(), ['/teams/hook-secret'])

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
