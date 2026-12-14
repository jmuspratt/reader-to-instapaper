import copy
import json
import os
import unittest
from unittest.mock import patch

import sync


class ArchiveSyncTests(unittest.TestCase):
    def test_reader_archive_preview_retry_and_success(self):
        state = {'synced': {
            'sent': {'url': 'https://example.com'},
            'skipped': {'url': 'https://example.com', 'marked_only': True},
            'other': {'url': 'https://other.com'},
        }}
        page = (200, {}, json.dumps({'bookmarks': [
            {'id': 42, 'url': 'https://example.com', 'archived': False}
        ]}).encode())
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}), patch.object(
            sync, 'fetch_reader_documents', return_value=[{'id': 'sent'}, {'id': 'skipped'}]
        ), patch.object(sync, 'save_state') as save:
            before = copy.deepcopy(state)
            with patch.object(sync, 'http', return_value=page) as http:
                sync.sync_reader_archives('test', state, True)
                self.assertEqual(http.call_count, 1)
                self.assertEqual(state, before)
                save.assert_not_called()
            with patch.object(sync, 'http', side_effect=[page, (500, {}, b'')]):
                self.assertEqual(sync.sync_reader_archives('test', state), 1)
                self.assertEqual(state, before)
            with patch.object(sync, 'http', side_effect=[page, (200, {}, b'{}')]) as http:
                self.assertEqual(sync.sync_reader_archives('test', state), 0)
                req = http.call_args.args[0]
                self.assertTrue(req.full_url.endswith('/42/move'))
                self.assertEqual(json.loads(req.data), {'section': 'archive'})
                self.assertIn('archived_in_instapaper_at', state['synced']['sent'])
                self.assertNotIn('archived_in_instapaper_at', state['synced']['skipped'])
            with patch.object(sync, 'http') as http:
                sync.sync_reader_archives('test', state)
                http.assert_not_called()


class LikesAndDeletionsTests(unittest.TestCase):
    def run_sync(self, state, page, responses=(), dry_run=False):
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}), patch.object(
            sync, 'http', side_effect=[(200, {}, json.dumps(page).encode()), *responses]
        ) as http, patch.object(sync, 'save_state'), patch.object(sync.time, 'sleep'):
            result = sync.sync_likes_and_deletions('test', state, dry_run)
            return result, http

    def test_explicit_delete_only_and_retry(self):
        state = {'synced': {
            'known': {'url': 'https://a', 'instapaper_id': 10},
            'missing': {'url': 'https://b'},
            'skipped': {'url': 'https://c', 'instapaper_id': 11, 'marked_only': True},
        }}
        page = {'bookmarks': [], 'deleted_ids': [10, 11]}
        before = copy.deepcopy(state)
        self.run_sync(state, page, dry_run=True)
        self.assertEqual(state, before)
        result, _ = self.run_sync(state, page, [(500, {}, b'')])
        self.assertEqual(result, 1)
        self.assertEqual(state, before)
        result, http = self.run_sync(state, page, [(204, {}, b'')])
        self.assertEqual(result, 0)
        self.assertEqual(http.call_args.args[0].method, 'DELETE')
        self.assertIn('deleted_in_reader_at', state['synced']['known'])
        self.assertNotIn('deleted_in_reader_at', state['synced']['missing'])
        self.assertNotIn('deleted_in_reader_at', state['synced']['skipped'])
        _, http = self.run_sync(state, page)
        self.assertEqual(http.call_count, 1)

    def test_like_preserves_tags_and_dry_run_state(self):
        state = {'synced': {'known': {'url': 'https://a'}}}
        page = {'bookmarks': [{'id': 10, 'url': 'https://a', 'liked': True}]}
        before = copy.deepcopy(state)
        self.run_sync(state, page, dry_run=True)
        self.assertEqual(state, before)
        read = (200, {}, json.dumps({'results': [{'tags': {'work': {'name': 'Work'}}}]}).encode())
        _, http = self.run_sync(state, page, [read, (200, {}, b'{}')])
        self.assertEqual(json.loads(http.call_args.args[0].data), {'tags': ['Work', 'liked']})
        self.assertEqual(state['synced']['known']['instapaper_id'], 10)
        self.assertIn('liked_in_reader_at', state['synced']['known'])
        _, http = self.run_sync(state, page)
        self.assertEqual(http.call_count, 1)


class BookmarkIdentityTests(unittest.TestCase):
    def test_bookmark_id_from_response_shapes(self):
        cases = {
            b'{"id": 7, "url": "https://a"}': 7,
            b'{"bookmark": {"id": 7}}': 7,
            b'{"bookmarks": [{"id": 7}]}': 7,
            b'[{"type": "user", "user_id": 1}, {"type": "bookmark", "bookmark_id": 7}]': 7,
            b'{"id": "7"}': None,
            b'{"ok": true}': None,
            b'': None,
            b'not json': None,
        }
        for body, expected in cases.items():
            self.assertEqual(sync.bookmark_id_from_response(body), expected, body)

    def test_send_returns_bookmark_id(self):
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}):
            with patch.object(sync, 'http', return_value=(200, {}, b'{"id": 99}')):
                self.assertEqual(sync.send_to_instapaper('', '', 'https://a', 't'), (201, 99))
            with patch.object(sync, 'http', return_value=(200, {}, b'{"ok": true}')):
                self.assertEqual(sync.send_to_instapaper('', '', 'https://a', 't'), (201, None))
            with patch.object(sync, 'http', return_value=(400, {}, b'{"id": 99}')):
                self.assertEqual(sync.send_to_instapaper('', '', 'https://a', 't'), (400, None))

    def test_stored_id_wins_over_url(self):
        # Instapaper saved a cleaned URL; a different bookmark has the sent URL.
        by_id = {5: {'id': 5, 'url': 'https://a'}, 6: {'id': 6, 'url': 'https://a?utm=x'}}
        by_url = {b['url']: b for b in by_id.values()}
        item = {'url': 'https://a?utm=x', 'instapaper_id': 5}
        self.assertEqual(sync.find_bookmark(item, by_id, by_url)['id'], 5)
        self.assertIsNone(sync.find_bookmark({'url': 'https://a', 'instapaper_id': 9}, by_id, by_url))
        self.assertEqual(sync.find_bookmark({'url': 'https://a'}, by_id, by_url)['id'], 5)

    def test_like_and_archive_follow_stored_id_when_url_differs(self):
        state = {'synced': {'doc': {'url': 'https://a?utm=x', 'instapaper_id': 10}}}
        page = {'bookmarks': [{'id': 10, 'url': 'https://a', 'liked': True, 'archived': True}]}
        listing = (200, {}, json.dumps(page).encode())
        read = (200, {}, json.dumps({'results': [{'tags': {}}]}).encode())
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}), \
                patch.object(sync, 'save_state'), patch.object(sync.time, 'sleep'):
            with patch.object(sync, 'http', side_effect=[listing, read, (200, {}, b'{}')]):
                self.assertEqual(sync.sync_likes_and_deletions('test', state), 0)
            self.assertIn('liked_in_reader_at', state['synced']['doc'])
            with patch.object(sync, 'http', side_effect=[listing, (200, {}, b'{}')]) as http:
                self.assertEqual(sync.sync_archives('test', state), 0)
            self.assertIn('/update/doc/', http.call_args.args[0].full_url)
            self.assertIn('archived_in_reader_at', state['synced']['doc'])

    def test_archive_of_missing_reader_doc_is_recorded_not_failed(self):
        state = {'synced': {'gone': {'url': 'https://a', 'instapaper_id': 10}}}
        page = {'bookmarks': [{'id': 10, 'url': 'https://a', 'archived': True}]}
        listing = (200, {}, json.dumps(page).encode())
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}), \
                patch.object(sync, 'save_state'), patch.object(sync.time, 'sleep'):
            with patch.object(sync, 'http', side_effect=[listing, (404, {}, b'')]):
                self.assertEqual(sync.sync_archives('test', state), 0)
            self.assertIn('deleted_in_reader_at', state['synced']['gone'])
            self.assertNotIn('archived_in_reader_at', state['synced']['gone'])
            with patch.object(sync, 'http', side_effect=[listing]) as http:
                self.assertEqual(sync.sync_archives('test', state), 0)
            self.assertEqual(http.call_count, 1)  # listing only; no retry

    def test_delete_follows_stored_id_when_url_differs(self):
        state = {'synced': {'doc': {'url': 'https://a?utm=x', 'instapaper_id': 10}}}
        page = {'bookmarks': [], 'deleted_ids': [10]}
        with patch.dict(os.environ, {'INSTAPAPER_ACCESS_TOKEN': 'test'}), \
                patch.object(sync, 'save_state'), patch.object(sync.time, 'sleep'), \
                patch.object(sync, 'http', side_effect=[(200, {}, json.dumps(page).encode()), (204, {}, b'')]) as http:
            self.assertEqual(sync.sync_likes_and_deletions('test', state), 0)
        self.assertEqual(http.call_args.args[0].method, 'DELETE')
        self.assertIn('deleted_in_reader_at', state['synced']['doc'])


if __name__ == '__main__':
    unittest.main()
