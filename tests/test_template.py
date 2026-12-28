import unittest

from build import build
from tests.job import ROOT, TEMPLATE, defaults, script_items


class TemplateTest(unittest.TestCase):
    def test_is_built_from_the_current_sources(self):
        self.assertEqual(TEMPLATE, build(), 'run "python3 build.py"')

    def test_contains_the_script_unchanged(self):
        source = (ROOT / 'src/notify_author.py').read_text(encoding='utf-8')
        command = script_items()[-1]

        self.assertEqual(command.split("<<'NOTIFY_AUTHOR'\n")[1].rsplit('NOTIFY_AUTHOR\n', 1)[0], source)

    def test_gitlab_finds_nothing_to_interpolate_in_the_script(self):
        self.assertNotIn('$[[', (ROOT / 'src/notify_author.py').read_text(encoding='utf-8'))

    def test_declares_the_inputs(self):
        self.assertEqual(
            defaults(), {'allowed_domains': '', 'skip_if_author_triggered': 'true', 'teams_mention': 'false'}
        )

    def test_can_only_run_after_a_failure_and_cannot_change_the_result(self):
        job = TEMPLATE.split('\nnotify-author:\n')[1].split('\n  script:\n')[0]

        for line in ('stage: .post', '- when: on_failure', 'allow_failure: true', 'GIT_STRATEGY: none'):
            self.assertIn(line, job)
