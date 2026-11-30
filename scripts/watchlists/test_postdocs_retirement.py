import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bootstrap
import refresh


class PostdocRetirementTests(unittest.TestCase):
    def run_refresh(self, skip_postdocs):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / 'content' / 'watchlists'
            public = root / 'public' / 'watchlists'
            data.mkdir(parents=True)
            public.mkdir(parents=True)
            home = 'https://author.example/'
            vacancy = 'https://employer.example/vacancy'
            career = 'https://school.example/careers'
            publication = {'doi': '10.1/eligibility', 'journal': 'JF', 'published': '2024-01-01'}
            fixtures = {
                'corpus.json': {'works': [publication], 'journals': {}},
                'author-universe.json': {'authors': [{'name': 'Example Author', 'publications': [publication]}]},
                'author-watchlist.json': {'authors': [{'name': 'Example Author', 'homepage_url': home}]},
                'homepages.json': {'authors': [{'name': 'Example Author', 'approved': True, 'url': home}]},
                'rr.json': {'items': [{'id': 'paper', 'title': 'A Named Paper About Banking', 'authors': ['Example Author'], 'journal': 'JF', 'status': 'Reject & Resubmit', 'evidence_url': home, 'source_author': 'Example Author', 'last_verified': '2026-11-23'}]},
                'postdocs.json': {'items': [{'id': 'vacancy', 'title': 'Postdoctoral Research Fellow', 'source_url': vacancy, 'deadline': '2027-01-31', 'status': 'open', 'last_verified': '2026-11-23'}]},
                'schools.json': {'schools': [{'name': 'Example School', 'career_url': career, 'feed_status': 'not attempted', 'rank': 1}]},
                'meta.json': {'last_run': '2026-11-23'},
            }
            for name, obj in fixtures.items():
                (data / name).write_text(json.dumps(obj), encoding='utf8')
            for name in ['postdocs.json', 'schools.json']:
                (public / name).write_bytes((data / name).read_bytes())
            frozen = {str(path.relative_to(root)): path.read_bytes() for path in [data / 'postdocs.json', data / 'schools.json', public / 'postdocs.json', public / 'schools.json']}
            requests = []

            def fetch(url):
                requests.append(url)
                if url == home:
                    return url, '<p><a href="/paper.pdf">A Named Paper About Banking</a>. Revise &amp; Resubmit, Journal of Finance.</p>', None
                return url, '<h1>Postdoctoral Research Fellow</h1><p>Applications open. Apply by January 31, 2027.</p>', None

            args = ['refresh.py', '--as-of', '2026-11-30', '--fixed-author-list', '--skip-discovery']
            if skip_postdocs:
                args.append('--skip-postdocs')
            with patch.object(bootstrap, 'DATA', data), patch.object(refresh, 'DATA', data), patch.object(refresh, 'ROOT', root), patch.object(refresh, 'safe_get', side_effect=fetch), patch('sys.argv', args), contextlib.redirect_stdout(io.StringIO()):
                refresh.main()
            self.assertIn(home, requests)
            updated = json.loads((data / 'rr.json').read_text(encoding='utf8'))['items'][0]
            self.assertEqual(updated['status'], 'R&R')
            self.assertEqual(updated['last_verified'], '2026-11-30')
            self.assertEqual(json.loads((public / 'rr.json').read_text(encoding='utf8'))['items'][0], updated)
            meta = json.loads((data / 'meta.json').read_text(encoding='utf8'))
            self.assertEqual(meta['rr_last_run'], '2026-11-30')
            if skip_postdocs:
                self.assertNotIn(vacancy, requests)
                self.assertNotIn(career, requests)
                for name, content in frozen.items():
                    self.assertEqual((root / name).read_bytes(), content, name)
                self.assertFalse((data / 'history/2026-11-30-postdocs.json').exists())
                self.assertEqual(meta['last_run'], '2026-11-23')
            else:
                self.assertIn(vacancy, requests)
                self.assertIn(career, requests)
                self.assertEqual(json.loads((data / 'postdocs.json').read_text(encoding='utf8'))['items'][0]['last_verified'], '2026-11-30')
                self.assertTrue((data / 'history/2026-11-30-postdocs.json').exists())

    def test_retired_postdocs_are_not_fetched_or_changed_while_papers_refresh(self):
        self.run_refresh(skip_postdocs=True)

    def test_legacy_manual_refresh_behavior_remains_available(self):
        self.run_refresh(skip_postdocs=False)
