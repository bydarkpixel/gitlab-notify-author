"""Tell the author of a commit that its pipeline failed: by e-mail, Slack or Microsoft Teams.

The commit (author, title, branch name) is untrusted text: anyone can write anything into it.
GitLab Runner replaces "$NAME" in CI_COMMIT_TITLE, CI_COMMIT_AUTHOR and similar variables with the value
of the variable NAME, even a secret one. So never send the text of such a variable: ask the API of GitLab.
Exit code 0: every message was sent, or was skipped on purpose. Exit code 1: something is wrong.
"""

import json
import os
import re
import smtplib
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

TIMEOUT_SECONDS = 30
MAXIMUM_JOB_NAMES = 20
LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '::1')
# No "%" or "!": some mail servers read them as "forward this to another domain".
ADDRESS = re.compile(
    r"[A-Za-z0-9_+'=-]+(\.[A-Za-z0-9_+'=-]+)*"
    r'@([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]*[A-Za-z0-9]'
)
NOREPLY_NAMES = ('noreply', 'no-reply', 'donotreply', 'do-not-reply')


class Problem(Exception):
    """An error with a text that is safe to print: no tokens, passwords or webhook URLs."""


def log(message):
    print('notify-author: ' + message, flush=True)


def clean(text, limit=200):
    """One line without control, invisible or text direction characters."""
    visible = ''.join(' ' if unicodedata.category(character)[0] == 'C' else character for character in text)
    line = ' '.join(visible.split())
    return line if len(line) <= limit else line[: limit - 3] + '...'


def without_mentions(text):
    # A zero width space keeps "@everyone" and "@channel" from notifying anybody.
    return text.replace('@', '@\u200b')


def slack_escape(text):
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def parse_author(author):
    """Split "Name <email>" into a name and an address."""
    match = re.fullmatch(r'(.*)<([^<>]*)>\s*', author, re.DOTALL)
    if not match:
        return clean(author), ''
    return clean(match.group(1)), match.group(2)


def why_no_personal_message(address, allowed_domains):
    """Return an empty string when this address may get a message."""
    if not ADDRESS.fullmatch(address):
        return 'the commit has no usable author address'
    name, domain = address.lower().split('@')
    if name in NOREPLY_NAMES or set(domain.split('.')) & set(NOREPLY_NAMES):
        return address + ' is a noreply address'
    if domain not in allowed_domains:
        return 'the domain of ' + address + ' is not in allowed_domains'
    return ''


def read_allowed_domains(value):
    return [domain.lstrip('@').lower() for domain in re.split(r'[\s,;]+', value) if domain]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # A redirect would send the token or the message to another address.
    def redirect_request(self, *arguments):
        return None


def tls_context(authority_file=''):
    """Trust the public authorities, SSL_CERT_FILE and the given file."""
    context = ssl.create_default_context()
    # SSL_CERT_FILE replaces the public authorities, which Slack and Teams need.
    for path in (ssl.get_default_verify_paths().openssl_cafile, authority_file):
        if path and os.path.isfile(path):
            context.load_verify_locations(path)
    return context


def request(url, headers=None, body=None, require_https=True, authority_file=''):
    """Send GET, or POST with a JSON body. Return the response body and headers."""
    try:
        parts = urllib.parse.urlsplit(url)
        secure = parts.scheme == 'https' or parts.hostname in LOOPBACK_HOSTS
        if require_https and not secure:
            raise Problem('the URL has to start with https://')
        headers = dict(headers or {})
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json; charset=utf-8'
            data = json.dumps(body).encode()
        https = urllib.request.HTTPSHandler(context=tls_context(authority_file))
        opener = urllib.request.build_opener(NoRedirect, https)
        with opener.open(urllib.request.Request(url, data, headers), timeout=TIMEOUT_SECONDS) as response:
            return response.read().decode('utf-8', 'replace'), response.headers
    except urllib.error.HTTPError as error:
        raise Problem('HTTP status ' + str(error.code)) from None
    except urllib.error.URLError as error:
        raise Problem('cannot connect: ' + describe(error.reason)) from None
    except Problem:
        raise
    except Exception as error:
        # Other messages of urllib can contain the URL.
        raise Problem(describe(error)) from None


def describe(error):
    """The kind of an error, without its full message, which could contain a secret."""
    if isinstance(error, ssl.SSLCertVerificationError):
        return 'certificate check failed: ' + error.verify_message
    if isinstance(error, smtplib.SMTPResponseException):
        return type(error).__name__ + ', code ' + str(error.smtp_code)
    return type(error).__name__


def gitlab_get(environment, path, token_header, token):
    url = environment.get('CI_API_V4_URL', '') + '/projects/' + environment.get('CI_PROJECT_ID', '') + path
    # The runner sets this file when GitLab has a certificate of a private authority.
    authority_file = environment.get('CI_SERVER_TLS_CA_FILE', '')
    text, headers = request(url, {token_header: token}, require_https=False, authority_file=authority_file)
    return json.loads(text), headers


def commit_sha(environment):
    """Return the commit whose author we look for, or an empty string."""
    sha = environment.get('CI_COMMIT_SHA', '')
    source_sha = environment.get('CI_MERGE_REQUEST_SOURCE_BRANCH_SHA', '')
    # CI_COMMIT_SHA is then a temporary merge commit made by GitLab: its author is not who we look for.
    merged_result = environment.get('CI_MERGE_REQUEST_EVENT_TYPE', '') in ('merged_result', 'merge_train')
    return source_sha if merged_result or source_sha else sha


def read_commit(environment):
    """Return the facts about the commit and whether reading them worked."""
    sha = commit_sha(environment)
    path = '/repository/commits/' + urllib.parse.quote(sha, safe='') + '?stats=false'
    tokens = [('JOB-TOKEN', 'CI_JOB_TOKEN'), ('PRIVATE-TOKEN', 'NOTIFY_GITLAB_TOKEN')]
    reason = 'the pipeline has no commit'
    for header, variable in tokens:
        token = environment.get(variable, '')
        if not sha or not token:
            continue
        try:
            found, _ = gitlab_get(environment, path, header, token)
            author = found['author_name'] + ' <' + found['author_email'] + '>'
            return {'sha': sha, 'title': found['title'], 'author': author}, True
        except Exception as error:
            reason = str(error) if isinstance(error, Problem) else describe(error)
    log('cannot read the commit, so its author is unknown: ' + reason)
    log('GitLab before 18.4 needs NOTIFY_GITLAB_TOKEN for this, see the README')
    return {'sha': sha, 'title': '', 'author': ''}, False


def slugify(name):
    """Make the same slug as GitLab does for CI_COMMIT_REF_SLUG."""
    return re.sub('[^a-z0-9]', '-', name.lower())[:63].strip('-')


def branch_name(environment):
    """The branch, or its slug when the runner could have put the value of a variable into the name."""
    name = environment.get('CI_COMMIT_REF_NAME', '')
    slug = environment.get('CI_COMMIT_REF_SLUG', '')
    # The slug has no "$", so the runner cannot change it. It covers only the first 63 characters.
    return name if len(name) <= 63 and slugify(name) == slug else slug


def read_failed_jobs(environment):
    """Return the names of the failed jobs and whether reading them worked."""
    token = environment.get('NOTIFY_GITLAB_TOKEN', '')
    if not token:
        return [], True
    try:
        pipeline = environment.get('CI_PIPELINE_ID', '')
        path = '/pipelines/' + pipeline + '/jobs?scope%5B%5D=failed&per_page=100'
        jobs, headers = gitlab_get(environment, path, 'PRIVATE-TOKEN', token)
        names = [clean(job['name'], 80) for job in jobs if not job.get('allow_failure')]
        if len(names) > MAXIMUM_JOB_NAMES or headers.get('X-Next-Page'):
            names = names[:MAXIMUM_JOB_NAMES] + ['and more']
        return names, True
    except Exception as error:
        reason = str(error) if isinstance(error, Problem) else describe(error)
        log('cannot read the failed job names, sending without them: ' + reason)
        return [], False


def build_message(environment, commit, failed_jobs):
    name, address = parse_author(commit['author'])
    return {
        'project': clean(environment.get('CI_PROJECT_PATH', '')),
        'branch': clean(branch_name(environment)),
        'title': clean(commit['title']),
        'sha': clean(commit['sha'][:8]),
        'author_name': name,
        'author_address': address if ADDRESS.fullmatch(address) else '',
        'url': environment.get('CI_PIPELINE_URL', ''),
        'failed_jobs': failed_jobs,
    }


def message_lines(message, safe=str):
    """The text of a message, without the link. "safe" is applied to text from the repository."""
    author = safe(message['author_name']) or 'unknown'
    if message['author_address']:
        author += ' (' + message['author_address'] + ')'
    commit = safe(message['title']) + ' (' + message['sha'] + ')' if message['title'] else message['sha']
    lines = [
        'Project: ' + message['project'],
        'Branch: ' + safe(message['branch']),
        'Commit: ' + commit,
        'Author: ' + author,
    ]
    if message['failed_jobs']:
        lines.append('Failed jobs: ' + ', '.join(safe(job) for job in message['failed_jobs']))
    return lines


def send_email(environment, message, recipient):
    host = environment.get('NOTIFY_SMTP_HOST', '')
    security = environment.get('NOTIFY_SMTP_SECURITY', '') or 'starttls'
    user = environment.get('NOTIFY_SMTP_USER', '')
    sender = environment.get('NOTIFY_SMTP_FROM', '') or user
    envelope_sender = parseaddr(sender)[1]
    if security not in ('starttls', 'tls'):
        raise Problem('NOTIFY_SMTP_SECURITY has to be "starttls" or "tls"')
    if '@' not in envelope_sender:
        raise Problem('set NOTIFY_SMTP_FROM to the sender address')

    email = EmailMessage()
    email['From'] = sender
    email['To'] = recipient
    email['Subject'] = clean('Pipeline failed: ' + message['project'] + ' (' + message['branch'] + ')', 150)
    email['Date'] = formatdate()
    email['Message-ID'] = make_msgid(domain=envelope_sender.split('@')[-1])
    email['Auto-Submitted'] = 'auto-generated'
    email.set_content('\n'.join(message_lines(message) + ['', message['url'], '']))

    context = tls_context()
    try:
        port = int(environment.get('NOTIFY_SMTP_PORT', '') or (465 if security == 'tls' else 587))
        if security == 'tls':
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
        with server:
            if security == 'starttls':
                server.starttls(context=context)
            if user:
                server.login(user, environment.get('NOTIFY_SMTP_PASSWORD', ''))
            server.send_message(email, envelope_sender, [recipient])
    except Exception as error:
        raise Problem(describe(error)) from None


def slack_call(environment, method, query=None, body=None):
    url = (environment.get('NOTIFY_SLACK_API_URL', '') or 'https://slack.com/api').rstrip('/') + '/' + method
    if query:
        url += '?' + urllib.parse.urlencode(query)
    headers = {'Authorization': 'Bearer ' + environment.get('NOTIFY_SLACK_BOT_TOKEN', '')}
    text, _ = request(url, headers, body)
    try:
        answer = json.loads(text)
        if not answer['ok']:
            error = clean(str(answer.get('error')), 60)
            if error == 'users_not_found':
                return None
            raise Problem(method + ' answered ' + error)
    except (ValueError, KeyError, TypeError):
        raise Problem(method + ' gave an unexpected answer') from None
    return answer


def slack_text(message):
    lines = ['Pipeline failed'] + message_lines(message, without_mentions)
    return '\n'.join([slack_escape(line) for line in lines] + [slack_escape(message['url'])])


def slack_payload(message):
    return {'text': slack_text(message), 'mrkdwn': False, 'unfurl_links': False, 'unfurl_media': False}


def send_slack_direct_message(environment, message, recipient):
    """Return False when nobody in the workspace has this address."""
    found = slack_call(environment, 'users.lookupByEmail', query={'email': recipient})
    if found is None:
        return False
    try:
        user = found['user']['id']
    except (KeyError, TypeError):
        raise Problem('users.lookupByEmail gave an unexpected answer') from None
    body = dict(slack_payload(message), channel=user, parse='none')
    if slack_call(environment, 'chat.postMessage', body=body) is None:
        raise Problem('chat.postMessage answered users_not_found')
    return True


def teams_payload(message, mention):
    # TextRun shows text as it is. TextBlock would read Markdown, including links.
    body = [{'type': 'TextBlock', 'text': 'Pipeline failed', 'weight': 'Bolder', 'size': 'Medium'}]
    for line in message_lines(message, without_mentions):
        body.append({'type': 'RichTextBlock', 'inlines': [{'type': 'TextRun', 'text': line}]})
    card = {
        '$schema': 'http://adaptivecards.io/schemas/adaptive-card.json',
        'type': 'AdaptiveCard',
        'version': '1.2',
        'body': body,
        'actions': [{'type': 'Action.OpenUrl', 'title': 'Open the pipeline', 'url': message['url']}],
    }
    if mention:
        name = mention.split('@')[0]
        tag = '<at>' + name + '</at>'
        body.insert(1, {'type': 'TextBlock', 'text': tag})
        entity = {'type': 'mention', 'text': tag, 'mentioned': {'id': mention, 'name': name}}
        card['msteams'] = {'entities': [entity]}
    attachment = {'contentType': 'application/vnd.microsoft.card.adaptive', 'contentUrl': None, 'content': card}
    return {'type': 'message', 'attachments': [attachment]}


def attempt(label, action):
    """Run one delivery. Return whether it worked and what the action returned."""
    try:
        return True, action()
    except Problem as error:
        log(label + ' not sent: ' + str(error))
    except Exception as error:
        log(label + ' not sent: ' + describe(error))
    return False, None


def notify(environment):
    smtp = environment.get('NOTIFY_SMTP_HOST', '')
    slack_token = environment.get('NOTIFY_SLACK_BOT_TOKEN', '')
    slack_webhook = environment.get('NOTIFY_SLACK_WEBHOOK_URL', '')
    teams_webhook = environment.get('NOTIFY_TEAMS_WEBHOOK_URL', '')
    if not (smtp or slack_token or slack_webhook or teams_webhook):
        log(
            'nothing to do: set NOTIFY_SMTP_HOST, NOTIFY_SLACK_BOT_TOKEN, NOTIFY_SLACK_WEBHOOK_URL or '
            'NOTIFY_TEAMS_WEBHOOK_URL. Protected variables are empty on unprotected branches.'
        )
        return 1

    commit, commit_read = read_commit(environment)
    failed_jobs, jobs_read = read_failed_jobs(environment)
    message = build_message(environment, commit, failed_jobs)
    results = [commit_read, jobs_read]

    allowed_domains = read_allowed_domains(environment.get('NOTIFY_ALLOWED_DOMAINS', ''))
    recipient = parse_author(commit['author'])[1]
    refusal = why_no_personal_message(recipient, allowed_domains)
    if refusal:
        recipient = ''
    if (smtp or slack_token) and not allowed_domains:
        log('no personal message: the input allowed_domains is empty')
        results.append(False)
    elif (smtp or slack_token) and refusal:
        log('no personal message: ' + clean(refusal))

    if smtp and recipient:
        triggered_by = environment.get('GITLAB_USER_EMAIL', '')
        skip = environment.get('NOTIFY_SKIP_IF_AUTHOR_TRIGGERED', 'true') != 'false'
        if skip and recipient.lower() == triggered_by.lower():
            log('e-mail skipped: the author started this pipeline, GitLab writes to them itself')
        else:
            sent, _ = attempt('e-mail', lambda: send_email(environment, message, recipient))
            results.append(sent)
            if sent:
                log('e-mail sent to ' + recipient)

    direct_message_sent = False
    if slack_token and recipient:
        worked, found = attempt(
            'Slack direct message', lambda: send_slack_direct_message(environment, message, recipient)
        )
        results.append(worked)
        direct_message_sent = bool(found)
        if found:
            log('Slack direct message sent to ' + recipient)
        elif worked:
            log('no Slack direct message: no user with the address ' + recipient)

    if slack_webhook and not direct_message_sent:
        sent, _ = attempt('Slack channel message', lambda: request(slack_webhook, body=slack_payload(message)))
        results.append(sent)
        if sent:
            log('Slack channel message sent')

    if teams_webhook:
        mention = recipient if environment.get('NOTIFY_TEAMS_MENTION', '') == 'true' else ''
        sent, _ = attempt('Teams message', lambda: request(teams_webhook, body=teams_payload(message, mention)))
        results.append(sent)
        if sent:
            log('Teams message accepted by the webhook')

    return 0 if all(results) else 1


def main():
    try:
        return notify(os.environ)
    except Exception as error:
        log('failed: ' + describe(error))
        return 1


if __name__ == '__main__':
    sys.exit(main())
