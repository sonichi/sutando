#!/usr/bin/env python3
"""A served task's text is cleaned once, where it comes in, whatever field holds it.

One step covers every field of a served task that is text, a field this code does not know
included, before the task file and the saved copy of a held serve part ways. Ids, flags and signed
or sealed values are not text and stay as served, so a click and a reply still match.
Run: python3 tests/served-task-entry-cleaning.test.py
"""
from __future__ import annotations

import contextlib
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
_GW, _IMPORT_READS = isolate_then_import()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
sys.path.insert(1, str(REPO / 'packages' / 'ag2-sparrow'))
gw = importlib.import_module('ag2_sparrow.remote_gateway_bridge')
ltp = importlib.import_module('local_task_protocol')

TOKEN = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
EVENT = '$' + 'Zk3vQ9xLm2Nw8Rt5Yb1Hc7Jd4Gf6Sa0Pe_Uo-IiKlMn'
ACCOUNT = '@agent-0123456789abcdef0123456789abcdef:s'
CARD = 'card_' + '0123456789abcdef' * 2
SHA, DIGEST, HEX32 = '3f9a1c7e5b' * 4, '9f8e7d6c5b4a3210' * 4, '0a1b2c3d4e5f6071' * 2
UUID = '3f9a1c7e-5b3f-4a1c-9e5b-3f9a1c7e5b3f'
SEALED = 's1.B' + 'A' * 86 + '.' + 'A' * 16 + '.' + 'A' * 40
# Ordinary ids whose text merely contains the start of a named credential pattern: each stays as served.
LOOKALIKE_SENDERS = (
    '@maxapp-1:example.org', '@xoxo-2024:example.org', '@xoxb-1:example.org',
    '@eyJoe.a.b:example.org',
    '@1234567890:' + 'a' * 40 + '.example.org',
    '@ghp_team:example.org', '@ghs_runner-2:example.org',
    '@AKIA2024OPS:example.org',
    '@sk-team:example.org', '@task-sk-proj-builder:example.org',
)
# Ordinary account ids, long enough and separated enough to read as a credential to a pattern alone.
LONG_LOOKALIKE_SENDERS = (
    '@sk-customer-support-assistant-for-emea-region:s.space',
    '@team-sk-bratislava-office-meeting-room-booking:s.space',
    '@xoxo-2024-winter-campaign-agent:s.space',
    '@xapp-1-release-candidate-bot:s.space',
)
LOOKALIKE_WORKERS = ('linuxapp-1', 'boxapp-1', 'xoxo-2024', 'eyJob.v1.x', 'ghp_runner', 'AKIA-ops', 'sk-proj-builder',
                     '1234567890:' + 'a' * 40)
BASE = {'task': 'What is next?', 'source': 'ag2space', 'channel_id': '!r:s', 'source_room_id': '!r:s',
        'source_message_id': '$m', 'user_id': '@o:s', 'access_tier': 'owner'}
# One served field of each family that is text, with a made-up token in it, and words kept beside it.
FAMILIES = {
    'recent_tasks': ({'recent_tasks': [{'task_id': 'task-earlier', 'title': f'Rotate {TOKEN} today',
                                        'status': 'done', 'created_at': 1}]}, ''),
    'room_name': ({'room_name': f'Ops {TOKEN} room'}, 'room_name: Ops '),
    'sender_name': ({'sender_name': f'Sam {TOKEN}'}, 'sender_name: Sam '),
    'hook': ({'hook': {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s',
                       'note': f'kept words {TOKEN}'}}, 'kept words '),
    'summon': ({'summon': {'task_id': 'task-s', 'caused_by': '@o:s', 'room_id': '!r:s', 'database': 'db_1',
                           'row_id': 'row_1', 'comment': [f'kept words {TOKEN}']}}, 'kept words '),
    'onboarding': ({'onboarding': {'run_id': 'run_1', 'hint': f'kept words {TOKEN}'}}, 'kept words '),
    'agent_setup': ({'agent_setup': {'agent_id': 'agent_1', 'label': f'kept words {TOKEN}'}}, 'kept words '),
    'picker_args': ({'picker_command': 'add', 'picker_args': {'label': f'kept words {TOKEN}'}}, 'kept words '),
    'card_click': ({'card_click': {'card_id': CARD, 'action': f'Use {TOKEN} now'},
                    'reply_to_event': EVENT}, '"action":"Use '),
    'a field not known here': ({'made_up_note': {'deep': [f'kept words {TOKEN}', 7, None]}}, ''),
}


class Entry(unittest.TestCase):
    def written(self, tid, tiers=None, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = Path(tmp) / 'tasks'
            stack = contextlib.ExitStack()
            for name, value in dict(TASKS_DIR=tasks, RESULTS_DIR=Path(tmp) / 'results',
                                    _STATE=Path(tmp) / 'state', LOCAL_TIER='owner', TASK_PRELUDE='sutando',
                                    _load_tier_map=lambda: tiers or {}, _fleet_agent_ids=lambda: set(),
                                    _req=lambda *a, **k: (_ for _ in ()).throw(OSError('offline')),
                                    _log=lambda *_: None).items():
                stack.enter_context(patch.object(gw, name, value))
            stack.enter_context(patch.object(gw.local_task_protocol, 'local_time_value', lambda: 'fixed'))
            with stack:
                got = gw._write_task({'id': tid, **BASE, **kw})
                return (tasks / f'{got[0]}.txt').read_text()

    def test_a_token_in_any_text_field_reaches_neither_the_task_file_nor_the_saved_copy(self):
        for n, (family, (fields, kept)) in enumerate(FAMILIES.items()):
            with self.subTest(family=family):
                text = self.written(f'task-clean-{n}', **fields)
                self.assertNotIn(TOKEN, text)
                self.assertIn(kept, text, 'the words beside it are kept')
                saved, found = gw._cleaned_for_reserve({'id': f'task-clean-{n}', **BASE, **fields})
                self.assertNotIn(TOKEN, json.dumps(saved))
                self.assertIn('GitHub Token', found, 'and the saved copy records what was found')
                self.assertEqual(set(saved), {'id', *BASE, *fields}, 'no field is dropped')

    def test_what_is_found_is_named_once_for_the_agent_as_for_a_body(self):
        from_field = self.written('task-clean-note', room_name=f'Ops {TOKEN} room')
        from_body = self.written('task-clean-body', task=f'Use {TOKEN} now')
        notice = [ln for ln in from_body.splitlines() if ln.startswith('The bridge detected') and 'GitHub Token' in ln]
        self.assertTrue(notice, 'a body names what was redacted')
        for line in notice:
            self.assertIn(line, from_field.splitlines())

    def test_ids_flags_and_sealed_values_stay_as_served(self):
        served = {'id': 'task-ids', **BASE, 'source_message_id': EVENT, 'reply_to_event': EVENT,
                  'thread_root': EVENT, 'user_id': ACCOUNT, 'asked_by': ACCOUNT, 'addressed_to': ACCOUNT,
                  'room_members': f'{ACCOUNT}, @o:s', 'room_agent_members': ACCOUNT, 'mentions_you': True,
                  'lease_id': 'L' + '9f' * 20, 'made_up_parent_id': '9f' * 20,
                  'card_click': {'card_id': CARD, 'action': 'Approve'},
                  'hook': {'hook_id': '9f' * 16, 'fire_id': '7c' * 16, 'caused_by': ACCOUNT, 'note': 'plain words'},
                  'platform_card': {'card_url': 'https://s/card', 'card_sha256': '9f' * 32, 'sig': 'Zk3v' * 20,
                                    'key_id': 'k1', 'alg': 'ed25519'},
                  'room_name': 'Ops room', 'sender_name': 'Sam', 'made_up_note': {'deep': ['plain words', 7]}}
        self.assertEqual(gw._cleaned_served_fields(served), (served, []))
        self.assertEqual(gw._cleaned_for_reserve(served), (served, []))
        typed = {'id': 'task-sealed', **BASE, 'card_click': {'card_id': CARD, 'action': 'Approve',
                                                          'input': {'code': SEALED}}}
        self.assertEqual(gw._cleaned_served_fields(typed), (typed, []), 'a sealed value is kept byte for byte')
        self.assertEqual(gw._cleaned_for_reserve(typed), (typed, []))
        unsealed = {'card_click': {'card_id': CARD, 'action': 'Approve', 'input': {'code': f'kept words {TOKEN}'}}}
        self.assertNotIn(TOKEN, json.dumps(gw._cleaned_served_fields(unsealed)[0]), 'kept whole only while sealed')

    def test_a_task_with_nothing_to_redact_is_written_as_it_was_before_the_step(self):
        fields = dict(reply_to_event=EVENT, thread_root=EVENT, room_name='Ops room', sender_name='Sam',
                      card_click={'card_id': CARD, 'action': 'Approve'}, task='Approve',
                      hook={'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': ACCOUNT, 'note': 'plain words'},
                      picker_command='add', picker_args={'label': 'reviewer'}, made_up_note='plain words')
        with_step = self.written('task-same', **fields)
        with patch.object(gw, '_cleaned_served_fields', lambda task: (task, [])):
            without = self.written('task-same', **fields)
        self.assertEqual(with_step, without)
        self.assertIn(f'\nreply_to_event: {EVENT}\n', with_step)

    def test_a_click_and_the_reply_it_answers_still_match(self):
        card = importlib.import_module('agent_card')
        text = self.written('task-click', reply_to_event=EVENT, task='Approve',
                            card_click={'card_id': CARD, 'action': 'Approve'})
        parsed = ltp.parse_task_headers_trusted(text)
        self.assertIn(f'\nreply_to_event: {EVENT}\n', text, 'the event a reply is matched by')
        self.assertEqual(card.card_click(parsed.headers), {'card_id': CARD, 'action': 'Approve'})
        self.assertEqual(card.card_click(parsed.headers)['action'], ltp.sender_words(parsed))

    def test_a_click_whose_action_holds_a_token_is_written_as_its_words_are(self):
        card = importlib.import_module('agent_card')
        said = f'Use {TOKEN} now'
        text = self.written('task-click-token', reply_to_event=EVENT, task=said,
                            card_click={'card_id': CARD, 'action': said})
        parsed = ltp.parse_task_headers_trusted(text)
        self.assertNotIn(TOKEN, text)
        click = card.card_click(parsed.headers)
        self.assertEqual(click['card_id'], CARD)
        self.assertEqual(click['action'], ltp.sender_words(parsed), 'the click and the words are cleaned alike')

    def test_a_click_over_its_bound_stays_unusable_when_cleaning_would_shorten_it(self):
        over = {'card_click': {'card_id': CARD, 'action': 'ghp_' + 'A' * 1000}}
        self.assertEqual(gw._cleaned_served_fields(over)[0], {'card_click': 'invalid'})
        text = self.written('task-click-over', **over)
        self.assertIn('\ncard_click: invalid\n', text)
        self.assertEqual(gw._cleaned_for_reserve({'id': 'task-click-over', **BASE, **over})[0]['card_click'], 'invalid')

    def test_a_whole_value_that_is_a_commit_a_digest_or_an_id_is_not_a_secret(self):
        fields = {'summon': {'task_id': 'task-s', 'caused_by': '@o:s', 'room_id': '!r:s', 'database': 'db_1',
                             'row_id': 'row_1', 'digest': DIGEST, 'changes': [{'from': SHA[::-1], 'to': SHA}]},
                  'hook': {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s', 'digest': DIGEST,
                           'head': SHA, 'ref': HEX32, 'page': UUID, 'named': {SHA: 'by a commit'}}}
        served = {'id': 'task-shapes', **BASE, **fields}
        self.assertEqual(gw._cleaned_served_fields(served), (served, []))
        text = self.written('task-shapes', **fields)
        self.assertNotIn('SECURITY NOTICE', text, 'nothing was found, so nothing is announced')
        for kept in (DIGEST, SHA, HEX32, UUID):
            self.assertIn(kept, text)

    def test_a_hex_run_of_another_length_and_a_token_as_a_whole_value_are_still_cleaned(self):
        run = '3f9a1c7e5b2d' * 4                                    # 48: no commit, digest or id is this long
        text = self.written('task-hex-run', room_name=run)
        self.assertNotIn(run, text)
        self.assertIn('SECURITY NOTICE', text)
        whole = self.written('task-token-whole', hook={'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s',
                                                       'note': TOKEN})
        self.assertNotIn(TOKEN, whole)
        self.assertIn('SECURITY NOTICE', whole)

    def test_an_earlier_task_titled_with_a_commit_alone_announces_no_secret(self):
        fields = {'recent_tasks': [{'task_id': 'task-earlier', 'title': SHA, 'status': 'done', 'created_at': 1}]}
        self.assertEqual(gw._cleaned_served_fields({'id': 'task-later', **BASE, **fields})[1], [])
        self.assertNotIn('SECURITY NOTICE', self.written('task-later', **fields))

    def test_a_token_used_as_a_name_is_cleaned_and_two_that_clean_alike_are_both_kept(self):
        other = 'ghp_' + 'Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2'
        for family, fields in (
                ('hook', {'hook': {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s',
                                   'n': {TOKEN: 'first words', other: 'second words'}}}),
                ('picker_args', {'picker_command': 'add',
                                 'picker_args': {TOKEN: 'first words', other: 'second words'}})):
            with self.subTest(family=family):
                text = self.written(f'task-name-{family}', **fields)
                saved = gw._cleaned_for_reserve({'id': f'task-name-{family}', **BASE, **fields})[0]
                for where in (text, json.dumps(saved)):
                    self.assertNotIn(TOKEN, where)
                    self.assertNotIn(other, where)
                    self.assertIn('first words', where)
                    self.assertIn('second words', where, 'the second name is kept, not dropped')
                names = saved['hook']['n'] if family == 'hook' else saved['picker_args']
                self.assertEqual(list(names.values()), ['first words', 'second words'])
                self.assertTrue(list(names)[1].endswith(' (2)'), list(names))

    def test_a_value_nested_past_any_real_task_is_served_once_cleanly(self):
        deep = leaf = {}
        for _ in range(2000):
            leaf['in'] = {}
            leaf = leaf['in']
        leaf['note'] = f'Use {TOKEN} now'
        cleaned, found = gw._cleaned_served_fields({'id': 'task-deep', **BASE, 'made_up_note': deep})
        levels, at = 0, cleaned['made_up_note']
        while isinstance(at, dict):
            levels, at = levels + 1, at.get('in')
        self.assertEqual((at, found), (gw._TOO_DEEP, []))
        self.assertLessEqual(levels, gw._SERVED_DEPTH_MAX)
        self.assertIn('task: What is next?', self.written('task-deep', made_up_note=deep))
        saved = gw._cleaned_for_reserve({'id': 'task-deep', **BASE, 'made_up_note': deep})[0]
        self.assertNotIn(TOKEN, json.dumps(saved))

    def test_a_name_that_is_kept_in_one_place_is_text_everywhere_else(self):
        said = f'kept words {TOKEN}'
        ids = {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s'}
        for n, fields in enumerate((
                {'picker_command': 'add', 'picker_args': {'input': {'free_text': said}}},
                {'picker_command': 'add', 'picker_args': {'source': said}},
                {'picker_command': 'add', 'picker_args': {'x_id': said, 'y_id': TOKEN, 'z_ids': [said]}},
                {'hook': {**ids, 'input': {'code': said}, 'source': said, 'made_up_id': {'note': said}}},
                {'hook': {**ids, 'card_click': {'card_id': said, 'input': {'code': SEALED + ' ' + said}}}},
                {'made_up_id': {'note': said}, 'made_up_ids': [said]})):
            with self.subTest(fields=sorted(fields)):
                text = self.written(f'task-place-{n}', **fields)
                saved, found = gw._cleaned_for_reserve({'id': f'task-place-{n}', **BASE, **fields})
                self.assertNotIn(TOKEN, text, 'the task file')
                self.assertNotIn(TOKEN, json.dumps(saved), 'the saved copy')
                self.assertIn('GitHub Token', found)
                self.assertIn('kept words ', json.dumps(saved))
                if 'made_up_id' not in fields:
                    self.assertIn('kept words ', text, 'written, cleaned')

    def test_a_value_at_a_kept_place_that_is_not_of_its_shape_is_text(self):
        said = f'kept words {TOKEN}'
        for fields in ({'reply_to_event': said}, {'thread_root': said}, {'room_members': said},
                       {'hook': {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': said}},
                       {'platform_card': {'card_url': said, 'card_sha256': said, 'sig': said, 'key_id': said,
                                          'alg': said}},
                       {'mentions': [{'id': said, 'username': said}, said]}, {'signal': {'cid': said}}):
            with self.subTest(fields=sorted(fields)):
                cleaned, found = gw._cleaned_served_fields({'id': 'task-shape', **BASE, **fields})
                self.assertNotIn(TOKEN, json.dumps(cleaned))
                self.assertIn('GitHub Token', found)
        text = self.written('task-shape-file', reply_to_event=said)
        self.assertNotIn(TOKEN, text)
        self.assertIn('reply_to_event: kept words ', text)

    def test_the_depth_bound_holds_under_every_name(self):
        def nested():
            top = leaf = {}
            for _ in range(2000):
                leaf['in'] = {}
                leaf = leaf['in']
            leaf['note'] = f'Use {TOKEN} now'
            return top
        ids = {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': '@o:s'}
        for n, (fields, cut, rendered) in enumerate((
                ({'picker_command': 'add', 'picker_args': {'input': nested()}}, 1, True),
                ({'hook': {**ids, 'source': nested(), 'made_up_id': nested()}}, 2, True),
                ({'made_up_id': nested(), 'source_room_id': nested()}, 2, False))):
            with self.subTest(fields=sorted(fields)):
                saved = gw._cleaned_for_reserve({'id': f'task-deep-{n}', **BASE, **fields})[0]
                dumped = json.dumps(saved)
                self.assertNotIn(TOKEN, dumped)
                self.assertEqual(dumped.count(gw._TOO_DEEP), cut, 'each one is cut, whatever it is named')
                if rendered:
                    self.assertIn('task: What is next?', self.written(f'task-deep-{n}', **fields))
        click = {'card_click': {'card_id': CARD, 'action': 'Approve', 'input': nested()}}
        self.assertIn(gw._TOO_DEEP, json.dumps(gw._cleaned_served_fields(click)[0]), 'not sealed: walked, and bounded')

    def test_the_tier_is_worked_out_from_the_sender_as_served(self):
        plain, odd = '@capped:s', f'@capped:s, {TOKEN}'
        tiers = {plain: 'guest', odd: 'guest'}
        for n, sender in enumerate((plain, odd)):
            with self.subTest(sender=n):
                text = self.written(f'task-tier-{n}', tiers=tiers, user_id=sender)
                self.assertNotIn(TOKEN, text)
                self.assertEqual([ln for ln in text.splitlines() if ln.startswith('access_tier:')],
                                 ['access_tier: guest'], 'the cap on the sender holds')
        self.assertIn('access_tier: owner', self.written('task-tier-free', tiers=tiers, user_id='@free:s'))
        uncapped = self.written('task-tier-odd-free', tiers=tiers, user_id=f'@free:s, {TOKEN}')
        self.assertIn('\naccess_tier: guest\n', uncapped, 'an id that cleaning changes names no one, capped or not')
        with patch.object(gw, '_load_tier_map', lambda: tiers), patch.object(gw, 'LOCAL_TIER', 'owner'), \
                patch.object(gw, '_log', lambda *_: None):
            saved = gw._cleaned_for_reserve({'id': 'task-tier-held', **BASE, 'user_id': odd,
                                             'requested_access_tier': 'team', 'collaborator': True})[0]
            self.assertNotIn(TOKEN, json.dumps(saved))
            self.assertEqual(gw._sender_tier_and_collaborator(saved), ('guest', False),
                             'a later read of the saved copy cannot give more than the cap did')
            self.assertEqual(gw._sender_tier(saved), 'guest')
            with tempfile.TemporaryDirectory() as tmp:
                staged = Path(tmp) / 'task-tier-1.txt'
                staged.write_text(self.written('task-tier-1', tiers=tiers, user_id=odd))
                frozen, sender = gw._staged_policy_tier(staged)
                self.assertEqual((frozen, gw._tier_for(sender, frozen)), ('guest', 'guest'),
                                 'the tier read back from the task file')
                seen = Path(tmp) / 'last-owner-activity.json'
                with patch.object(gw, 'OWNER_ACTIVITY_FILE', seen):
                    gw._write_owner_activity(saved)
                self.assertFalse(seen.exists(), 'and no owner presence is recorded for it')

    def test_a_named_credential_alone_at_a_kept_place_is_cleaned(self):
        aws, jwt = 'AKIA' + 'ABCDEFGHIJKLMNOP', 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlLXBhcnQ'
        ids = {'fire_id': 'fire_1', 'caused_by': '@o:s'}
        for fields, secret in (({'requested_worker': TOKEN}, TOKEN), ({'asked_by': '@' + TOKEN}, TOKEN),
                               ({'priority': aws}, aws), ({'ui_origin': jwt}, jwt),
                               ({'hook': {**ids, 'hook_id': TOKEN}}, TOKEN),
                               ({'card_click': {'card_id': TOKEN, 'action': 'Approve'}}, TOKEN),
                               ({'room_members': f'@o:s, @{TOKEN}'}, TOKEN)):
            with self.subTest(fields=sorted(fields)):
                cleaned, found = gw._cleaned_served_fields({'id': 'task-named', **BASE, **fields})
                self.assertNotIn(secret, json.dumps(cleaned))
                self.assertTrue(found)
        for fields in ({'reply_to_event': '$' + TOKEN}, {'session_scope': TOKEN}, {'access_tier': TOKEN},
                       {'event_type': TOKEN}, {'mentions_you': TOKEN}):
            with self.subTest(fields=sorted(fields)):
                self.assertNotIn(TOKEN, json.dumps(gw._cleaned_served_fields({'id': 'task-word', **fields})[0]))
        random_id = '$sk-' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0'
        kept = {'id': 'task-event', 'reply_to_event': random_id, 'thread_root': random_id}
        self.assertEqual(gw._cleaned_served_fields(kept), (kept, []), 'an event id is random: its prefix is chance')
        text = self.written('task-named-file', requested_worker=TOKEN)
        self.assertNotIn(TOKEN, text)
        self.assertIn('SECURITY NOTICE', text)
        saved = gw._cleaned_for_reserve({'id': 'task-named-file', **BASE, 'requested_worker': TOKEN})[0]
        self.assertNotIn(TOKEN, json.dumps(saved))

    def test_a_named_credential_beside_other_characters_at_a_kept_place_is_cleaned(self):
        for fields in ({'requested_worker': 'worker:' + TOKEN}, {'requested_worker': 'audit:' + TOKEN},
                       {'source': 'audit:' + TOKEN}, {'source': TOKEN + '.x'}, {'requested_worker': TOKEN + ':x'},
                       {'hook': {'hook_id': 'hk:' + TOKEN, 'fire_id': 'fire_1', 'caused_by': '@o:s'}},
                       {'asked_by': '@team.' + TOKEN}, {'room_members': f'@o:s, @x.{TOKEN}'},
                       {'user_id': f'@o:s {TOKEN}'}, {'source_room_id': f'!r:s,{TOKEN}'},
                       {'requested_worker': 'worker%3A' + TOKEN},
                       {'platform_card': {'card_url': 'https://example.org/card?k%3D' + TOKEN}}):
            with self.subTest(fields=sorted(fields)):
                cleaned, found = gw._cleaned_served_fields({'id': 'task-beside', **fields})
                self.assertNotIn(TOKEN, json.dumps(cleaned))
                self.assertIn('GitHub Token', found, 'and it is announced')
        real = {'id': 'task-real', 'requested_worker': 'pro-fast.worker_2', 'source': 'ag2space',
                'asked_by': '@agent-0123456789abcdef:server.example', 'channel_id': '!room:server.example',
                'hook': {'hook_id': 'hk_01HZX4T7Q9', 'fire_id': 'fire:2026-01-02T03:04:05Z', 'caused_by': '@o:s'}}
        self.assertEqual(gw._cleaned_served_fields(real), (real, []), 'real values come through unchanged')
        text = self.written('task-beside-file', requested_worker='worker:' + TOKEN)
        self.assertNotIn(TOKEN, text)
        self.assertIn('requested_worker: worker:', text)
        self.assertIn('SECURITY NOTICE', text)
        self.assertNotIn(TOKEN, json.dumps(gw._cleaned_for_reserve(
            {'id': 'task-beside-file', **BASE, 'requested_worker': 'worker:' + TOKEN})[0]))

    def test_an_id_that_only_contains_a_patterns_prefix_stays_as_served(self):
        for n, sender in enumerate(LOOKALIKE_SENDERS):
            with self.subTest(sender=sender[:14]):
                served = {'id': f'task-prefix-{n}', **BASE, 'user_id': sender, 'asked_by': sender,
                          'room_members': f'@o:s, {sender}', 'mentions': [{'id': sender}]}
                self.assertEqual(gw._cleaned_served_fields(served), (served, []))
                text = self.written(f'task-prefix-{n}', user_id=sender)
                self.assertIn(f'\nuser_id: {sender}\n', text)
                self.assertIn('\naccess_tier: owner\n', text, 'and its sender keeps the tier it was served with')
                self.assertNotIn('SECURITY NOTICE', text)
                with patch.object(gw, '_load_tier_map', lambda: {}), patch.object(gw, 'LOCAL_TIER', 'owner'), \
                        patch.object(gw, '_log', lambda *_: None):
                    saved, found = gw._cleaned_for_reserve(served)
                    self.assertEqual((saved, found), (served, []), 'the saved copy')
                    self.assertEqual(gw._sender_tier_and_collaborator(saved), ('owner', False))
        for n, worker in enumerate(LOOKALIKE_WORKERS):
            with self.subTest(worker=worker):
                served = {'id': f'task-worker-{n}', **BASE, 'requested_worker': worker, 'channel_id': f'!{worker}room:s',
                          'summon': {'task_id': 'task-s', 'caused_by': '@o:s', 'room_id': '!r:s', 'database': 'db_1',
                                     'row_id': worker},
                          'platform_card': {'card_url': f'https://example.org/{worker}/card', 'card_sha256': '9f' * 32,
                                            'sig': 'Zk3v' * 20, 'key_id': 'k1', 'alg': 'ed25519'}}
                self.assertEqual(gw._cleaned_served_fields(served), (served, []))
                self.assertEqual(gw._cleaned_for_reserve(served), (served, []), 'the saved copy')
                text = self.written(f'task-worker-{n}', requested_worker=worker)
                self.assertIn(f'\nrequested_worker: {worker}\n', text)
                self.assertIn('\naccess_tier: owner\n', text)
                self.assertNotIn('SECURITY NOTICE', text)

    def test_a_whole_account_or_room_id_is_kept_whatever_its_name_resembles(self):
        tiers = (('owner', {'access_tier': 'owner'}, ('owner', False)),
                 ('team', {'access_tier': 'guest', 'requested_access_tier': 'team', 'collaborator': True},
                  ('team', True)))
        for n, sender in enumerate(LONG_LOOKALIKE_SENDERS):
            room = '!' + sender[1:]
            for tier, attested, resolved in tiers:
                with self.subTest(sender=sender[:16], tier=tier):
                    served = {'id': f'task-long-{n}-{tier}', **BASE, **attested, 'user_id': sender,
                              'asked_by': sender, 'addressed_to': sender, 'room_members': f'@o:s, {sender} (+3 more)',
                              'mentions': [{'id': sender}, sender], 'channel_id': room, 'source_room_id': room,
                              'hook': {'hook_id': 'hk_1', 'fire_id': 'fire_1', 'caused_by': sender}}
                    self.assertEqual(gw._cleaned_served_fields(served), (served, []))
                    text = self.written(f'task-long-{n}-{tier}', **{k: v for k, v in served.items() if k != 'id'})
                    self.assertIn(f'\nuser_id: {sender}\n', text)
                    self.assertIn(f'\naccess_tier: {tier}\n', text, 'the tier it was served with')
                    self.assertNotIn('The bridge detected and redacted', text)
                    with patch.object(gw, '_load_tier_map', lambda: {}), patch.object(gw, 'LOCAL_TIER', 'owner'), \
                            patch.object(gw, '_log', lambda *_: None):
                        saved, found = gw._cleaned_for_reserve(served)
                        self.assertEqual((saved, found), (served, []), 'the saved copy')
                        self.assertEqual(gw._sender_tier_and_collaborator(saved), resolved)

    def test_a_kept_place_takes_its_own_words_and_an_event_place_its_own_forms(self):
        short = 'xoxb-1a2b3c'                                       # a token's prefix: too short for the search
        for fields in ({'priority': short}, {'session_scope': short}, {'mentions_you': short},
                       {'reply_to_event': '$' + short}, {'thread_root': '$' + short}):
            with self.subTest(fields=sorted(fields)):
                cleaned, found = gw._cleaned_served_fields({'id': 'task-own-words', **fields})
                self.assertNotIn(short, json.dumps(cleaned), 'not a word of that field, so it is text')
                self.assertTrue(found)
        self.assertEqual(gw._cleaned_served_fields({'requested_worker': short})[0], {'requested_worker': short})

    def test_an_event_id_is_opaque_only_in_its_random_form(self):
        for place in ('reply_to_event', 'thread_root', 'source_message_id'):
            with self.subTest(place=place):
                legacy = {'id': 'task-legacy', place: f'${TOKEN}:server.example'}
                cleaned, found = gw._cleaned_served_fields(legacy)
                self.assertNotIn(TOKEN, json.dumps(cleaned), 'the older form is tested like any id')
                self.assertIn('GitHub Token', found)
                for real in ('$15012345678abcDEF:server.example', EVENT, '$sk-' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0'):
                    kept = {'id': 'task-event', place: real}
                    self.assertEqual(gw._cleaned_served_fields(kept), (kept, []), real[:6])
        nested = {'id': 'task-signal', 'signal': {'cid': 'cid-1', 'source_root': f'${TOKEN}:server.example'}}
        self.assertNotIn(TOKEN, json.dumps(gw._cleaned_served_fields(nested)[0]))

    def test_cleaning_a_cleaned_task_again_changes_nothing(self):
        served = {'id': 'task-again', **BASE, 'sender_name': 'vault set K V', 'room_name': f'Ops {TOKEN} room',
                  'made_up_note': ['vault set OTHER hunter2secret and more', {TOKEN: 'named'}]}
        once, found = gw._cleaned_served_fields(served)
        self.assertNotEqual(once['sender_name'], 'vault set K V')
        self.assertTrue(once['sender_name'].startswith('vault set K ['), once['sender_name'])
        self.assertIn('vault-set command', found)
        self.assertEqual(gw._cleaned_served_fields(once), (once, []), 'a second pass finds and changes nothing')
        saved = gw._cleaned_for_reserve(once)[0]
        self.assertEqual({k: saved[k] for k in ('sender_name', 'room_name', 'made_up_note')},
                         {k: once[k] for k in ('sender_name', 'room_name', 'made_up_note')})
        self.assertEqual(gw._cleaned_served_fields(saved), (saved, []), 'nor a third, as a held serve makes')

    def test_the_fields_with_a_step_of_their_own_are_left_to_it(self):
        for field in gw._SERVED_OWN_CLEANING:
            served = {field: f'Use {TOKEN} now'}
            self.assertEqual(gw._cleaned_served_fields(served), (served, []), field)


if __name__ == '__main__':
    unittest.main(verbosity=2)
