# gitlab-notify-author

When a GitLab pipeline fails, tell the author of the commit, by e-mail, Slack or Microsoft Teams.

GitLab writes to the person who triggered the pipeline. That is often a bot, a schedule or the owner of an API token, so the author of the commit never hears about the failure ([gitlab#20281](https://gitlab.com/gitlab-org/gitlab/-/issues/20281)).

- **One job, added with `include`.** It runs only after a failure, and it cannot change the result of the pipeline.
- **Nothing to download.** The Python script is inside the template and uses only the standard library.
- **Careful with strangers.** Anyone can write any address into a commit, so personal messages go only to your domains.

## Install

Add this to `.gitlab-ci.yml`:

```yaml
include:
  - remote: 'https://raw.githubusercontent.com/bydarkpixel/gitlab-notify-author/v0.1.1/templates/notify-author.yml'
    inputs:
      allowed_domains: 'example.com'
```

You need GitLab 18.4 or newer, and a runner that can run Docker images. GitLab 17.0 to 18.3 works too, but there the job needs [`NOTIFY_GITLAB_TOKEN`](#reading-the-commit-and-the-names-of-the-failed-jobs), because `CI_JOB_TOKEN` could not read a commit yet. A tag can be moved. To accept only the exact file you have read, add [`integrity`](https://docs.gitlab.com/ci/yaml/#includeintegrity) (GitLab 17.9 or newer):

```sh
curl -sL https://raw.githubusercontent.com/bydarkpixel/gitlab-notify-author/v0.1.1/templates/notify-author.yml | openssl dgst -sha256 -binary | base64
```

and write the result as `integrity: 'sha256-...'` under `remote`.

## Set up

Add the variables for the services you want in **Settings > CI/CD > Variables**. You can use one service or several.

Set passwords, tokens and webhook URLs to **Masked** and clear **Expand variable reference**. A masked value cannot contain spaces.

### E-mail

| Variable | Default | Value |
| --- | --- | --- |
| `NOTIFY_SMTP_HOST` | | your mail server |
| `NOTIFY_SMTP_SECURITY` | `starttls` | `starttls` or `tls` (implicit TLS) |
| `NOTIFY_SMTP_PORT` | `587`, with `tls` `465` | |
| `NOTIFY_SMTP_USER` | | leave empty for a server without sign-in |
| `NOTIFY_SMTP_PASSWORD` | | |
| `NOTIFY_SMTP_FROM` | the user | the sender, for example `CI <ci@example.com>` |

The connection is always encrypted and the certificate is always checked. For a private certificate authority, set `SSL_CERT_FILE` to a [file variable](https://docs.gitlab.com/ci/variables/#use-file-type-cicd-variables) with its certificate. The public authorities stay trusted. If your GitLab itself uses a private authority, and the runner knows it, the job uses that one without any setting.

### Slack

For a **direct message**, [create a Slack app](https://api.slack.com/apps) with the bot scopes `chat:write`, `users:read` and `users:read.email`, install it, and set `NOTIFY_SLACK_BOT_TOKEN`. The author is found by the address of the commit.

For a **channel message**, set `NOTIFY_SLACK_WEBHOOK_URL` to an [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks). With both variables, the channel gets the message only when the direct message could not be sent.

### Microsoft Teams

The old Office 365 connector webhooks were retired. In Teams, open the menu of a channel or chat, choose **Workflows**, and create a flow from the template **Send webhook alerts to a channel** (or the one for a chat). Set `NOTIFY_TEAMS_WEBHOOK_URL` to the URL it shows.

This posts to **that channel or chat**, not to the author privately. With the input `teams_mention: true` the card also mentions the author, using the commit address as the Teams sign-in name. Microsoft documents this kind of mention for bots and for the retired connectors, **not for Workflows**, so try it in your tenant before you rely on it.

### Reading the commit and the names of the failed jobs

The job asks the GitLab API for the title and the author of the commit, with `CI_JOB_TOKEN`. GitLab allows this since version 18.4.

`CI_JOB_TOKEN` is not allowed to list jobs. To have their names in the message, set `NOTIFY_GITLAB_TOKEN` to a [project access token](https://docs.gitlab.com/user/project/settings/project_access_tokens/) with the scope `read_api`. Without it the message has only the link. On GitLab 17.0 to 18.3 this token is required, because it also reads the commit. When the commit cannot be read, nobody gets a personal message.

## The message

```text
Project: acme/shop
Branch: main
Commit: Add the basket (a1b2c3d4)
Author: Jane Doe (jane@example.com)
Failed jobs: unit, lint

https://gitlab.example.com/acme/shop/-/pipelines/99
```

The job log says what was sent, or why not.

## Options

| Input | Default | What it does |
| --- | --- | --- |
| `allowed_domains` | empty | domains that may get an e-mail, a direct message or a mention, separated by commas. Subdomains have to be listed. Empty: no personal messages |
| `skip_if_author_triggered` | `true` | no **e-mail** when the author started the pipeline, because GitLab already writes to that person. Slack and Teams messages are still sent |
| `teams_mention` | `false` | mention the author in the Teams card |

To change the job, write it again with the keys you need. For example, for a runner with tags, or to stay quiet on some branches:

```yaml
notify-author:
  tags: [docker]
  rules:
    - if: $CI_COMMIT_BRANCH =~ /^experiment/
      when: never
    - when: on_failure
```

The job ends with code `0` when every message was sent or skipped on purpose. It ends with code `1` when something is wrong, for example a refused password or no variables at all. GitLab then shows the job with a warning.

## Good to know

**When the job does not run:**

- Only jobs with `allow_failure: true` failed. This includes manual jobs that are optional.
- The pipeline is blocked at a manual job and nothing has failed yet.
- The configuration is invalid, so there are no jobs at all.
- The failed job is itself in the stage `.post`.
- The pipeline was canceled.

A job that fails later, for example a manual job started after the pipeline ended, or a job that you retry, may not send a second message.

**Merge requests.** The job is part of merge request pipelines too. In a [merged results pipeline](https://docs.gitlab.com/ci/pipelines/merged_results_pipelines/) or a merge train, GitLab builds a temporary merge commit, so `CI_COMMIT_AUTHOR` is not the author of your change. The job then reads the last commit of the source branch instead. If your project runs a branch pipeline and a merge request pipeline for the same push, you get a message for each.

**Who the author is.** Only the author of the last commit of the pipeline is told. After a merge, that is the author of the merge commit. A scheduled pipeline also writes to the author of the last commit, who may not have caused the failure.

**Addresses that get nothing:** `noreply` addresses, including the [private commit e-mail of GitLab](https://docs.gitlab.com/user/profile/#use-an-automatically-generated-private-commit-email), and addresses with characters outside letters, digits and `. _ + ' = -`.

**Secrets and branches.** A [protected variable](https://docs.gitlab.com/ci/variables/#protect-a-cicd-variable) exists only on protected branches and tags. The branches that fail are usually not protected, so do not protect these variables, or only they will notify nobody. That means that everyone who can push a branch can read them in a job of their own. Use a mail account and tokens that can do nothing but send these messages.

**Forks.** A pipeline of a merge request from a fork runs in the fork, without your variables, so nothing is sent. When a member of your project runs it in your project, it can use your variables, and it uses the configuration from the fork. [Read the changes first](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/#run-pipelines-in-the-parent-project).

**No text from variables.** GitLab replaces `$NAME` in a commit title or a branch name with the value of that variable before a job sees it, also when the variable is a secret. So the job never sends the texts of `CI_COMMIT_TITLE`, `CI_COMMIT_AUTHOR` or `CI_COMMIT_BRANCH` as they are. The commit comes from the API, and a branch whose name was changed this way is shown in its short form from `CI_COMMIT_REF_SLUG`. **Version 0.1.0 did send these texts.** If you used it, update, and change the secrets of a project where strangers can push or where such a message was sent.

**Inside your domains.** Someone who can push can send a colleague a message with a commit title of their choice. The title is shown as text: it cannot add mail headers, Slack or Teams markup, or mention a channel. A mail or chat program may still turn a link in it into a clickable link.

A webhook that answers "accepted" does not prove that Teams posted the message: check the run history of the flow.

## Development

The script is in `src/notify_author.py`. After a change run `python3 build.py`, which writes `templates/notify-author.yml`. A test fails when you forget.

```sh
python3 -m unittest
ruff check . && ruff format --check .
```

The tests run the job from the template against fake mail, Slack and Teams servers on your computer. They need the `openssl` command and a Python built with OpenSSL: the Python that comes with macOS ignores the test certificate.

## Help

Questions and bugs: [open an issue](https://github.com/bydarkpixel/gitlab-notify-author/issues). If you want somebody to set this up for you, write to [DarkPixel](https://dark-pixel.com).

## License

MIT
