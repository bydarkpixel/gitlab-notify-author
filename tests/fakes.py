"""Fake SMTP and HTTP servers on 127.0.0.1, with a throwaway certificate authority."""

import base64
import json
import socketserver
import ssl
import subprocess
import threading
import time
import urllib.parse
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EXTENSIONS = """
[req]
distinguished_name = name
[name]
[authority]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[server]
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1, DNS:localhost
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def make_certificates(directory):
    """Return the paths of the authority, the server certificate and its key."""
    directory = Path(directory)
    (directory / 'openssl.cnf').write_text(EXTENSIONS)

    def openssl(arguments):
        subprocess.run(['openssl', *arguments.split()], cwd=directory, check=True, capture_output=True)

    new_key = 'req -newkey rsa:2048 -nodes -config openssl.cnf'
    openssl(f'{new_key} -x509 -days 2 -subj /CN=TestAuthority -extensions authority -keyout ca.key -out ca.pem')
    openssl(f'{new_key} -subj /CN=localhost -keyout server.key -out server.csr')
    openssl(
        'x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 '
        '-extfile openssl.cnf -extensions server -out server.pem'
    )
    return directory / 'ca.pem', directory / 'server.pem', directory / 'server.key'


def serve(server):
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
    return server


class SmtpHandler(socketserver.BaseRequestHandler):
    def handle(self):
        fake = self.server.fake
        self.encrypted = fake.mode == 'tls'
        self.connect(fake.context.wrap_socket(self.request, server_side=True) if self.encrypted else self.request)
        try:
            self.reply('220 fake')
            self.converse(fake)
        finally:
            self.reader.close()
            self.connection.close()

    def connect(self, connection):
        self.connection = connection
        self.reader = connection.makefile('rb')

    def reply(self, text):
        self.connection.sendall((text + '\r\n').encode())

    def converse(self, fake):
        sender, recipients = None, []
        while True:
            line = self.reader.readline().decode('utf-8', 'replace').rstrip('\r\n')
            if not line:
                return
            fake.commands.append(line)
            verb = line.split(' ')[0].upper()
            if verb == 'EHLO':
                extensions = ['fake', 'AUTH PLAIN']
                if fake.mode == 'starttls' and not self.encrypted:
                    extensions.append('STARTTLS')
                self.reply('\r\n'.join('250-' + item for item in extensions[:-1]) + '\r\n250 ' + extensions[-1])
            elif verb == 'STARTTLS':
                self.reply('220 go')
                self.reader.close()
                self.connect(fake.context.wrap_socket(self.connection, server_side=True))
                self.encrypted = True
            elif verb == 'AUTH':
                _, user, password = base64.b64decode(line.split(' ')[2]).decode().split('\0')
                fake.logins.append((user, password, self.encrypted))
                self.reply('535 no' if password == fake.wrong_password else '235 ok')
            elif verb == 'MAIL':
                sender = line.split(':', 1)[1].split(' ')[0].strip('<>')
                self.reply('250 ok')
            elif verb == 'RCPT':
                recipients.append(line.split(':', 1)[1].split(' ')[0].strip('<>'))
                self.reply('250 ok')
            elif verb == 'DATA':
                self.reply('354 go')
                data = b''
                while True:
                    chunk = self.reader.readline()
                    if chunk in (b'.\r\n', b''):
                        break
                    data += chunk[1:] if chunk.startswith(b'.') else chunk
                fake.messages.append(
                    {
                        'from': sender,
                        'recipients': recipients,
                        'encrypted': self.encrypted,
                        'email': message_from_bytes(data, policy=policy.default),
                    }
                )
                self.reply('250 ok')
            elif verb == 'QUIT':
                self.reply('221 bye')
                return
            else:
                self.reply('250 ok')


class FakeSmtp:
    """mode: "starttls", "tls" or "plain" (offers no encryption)."""

    wrong_password = 'wrong-password'

    def __init__(self, certificate, key, mode='starttls'):
        self.mode = mode
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(certificate), str(key))
        self.messages, self.logins, self.commands = [], [], []
        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), SmtpHandler)
        server.fake = self
        server.handle_error = lambda *arguments: None
        self.server = serve(server)
        self.port = server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class HttpHandler(BaseHTTPRequestHandler):
    def answer(self):
        fake = self.server.fake
        parts = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get('Content-Length') or 0)
        fake.requests.append(
            {
                'method': self.command,
                'path': parts.path,
                'query': urllib.parse.parse_qs(parts.query),
                'headers': {name.lower(): value for name, value in self.headers.items()},
                'body': json.loads(self.rfile.read(length)) if length else None,
            }
        )
        status, body, headers = fake.routes.get(parts.path, (404, {}, {}))
        if fake.refuse_job_token and 'JOB-TOKEN' in self.headers:
            status, body = 404, {}
        time.sleep(fake.delay)
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = answer

    def log_message(self, *arguments):
        pass


class FakeHttp:
    def __init__(self, certificate=None, key=None):
        self.requests, self.routes, self.delay, self.refuse_job_token = [], {}, 0, False
        server = ThreadingHTTPServer(('127.0.0.1', 0), HttpHandler)
        server.fake = self
        server.handle_error = lambda *arguments: None
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(certificate), str(key))
            server.socket = context.wrap_socket(server.socket, server_side=True)
        self.server = serve(server)
        self.url = ('https' if certificate else 'http') + '://127.0.0.1:' + str(server.server_address[1])

    def route(self, path, body='', status=200, headers=None):
        self.routes[path] = (status, body, headers or {})

    def paths(self):
        return [request['path'] for request in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
