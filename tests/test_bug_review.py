import asyncio
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from barnabus import bug_review as bridge, core, review_crypto
import time
import os
import json


class Forum:
    id = 10
    visible = False

    def __init__(self, guild):
        self.guild = guild

    def permissions_for(self, role):
        return NS(view_channel=self.visible)

    async def archived_threads(self, limit):
        for t in self.archives[:limit]:
            yield t


class Thread:
    id, parent_id, name = 100, 10, 'Loading regression'
    archived = locked = False

    def __init__(self, guild):
        self.guild = guild
        self.messages = [message(102), message(101), message(100)]
        self.send = AsyncMock(return_value=NS(id=999))

    async def history(self, limit, **kwargs):
        for m in self.messages[:limit]:
            yield m

    async def fetch_message(self, mid):
        return next(m for m in self.messages if m.id == mid)


def message(mid, author=42):
    return NS(id=mid, author=NS(id=author), content='Report ' + str(mid),
              created_at=datetime.now(timezone.utc) - timedelta(days=1), edited_at=None, attachments=[], embeds=[])


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp("review-keys")
    private, public = directory/'review.private.pem', directory/'review.public.pem'
    review_crypto.generate_keypair(private, public)
    return private, public


@pytest.fixture
def env(monkeypatch, tmp_path, keys):
    for k, v in dict(BugReviewEnabled=True, BugReviewPostingEnabled=True,
                     BugReviewGuildID=1, BugReviewInternalForumIDs=[10], BugReviewPublicForumIDs=[20],
                     BugReviewDirectory=str(tmp_path), BugReviewPublicKeyPath=str(keys[1]), EnableMessageContentIntent=True,
                     BugReviewMessagesPerThread=100, BugReviewThreadsPerForum=100).items():
        monkeypatch.setitem(core.config, k, v)
    guild = NS(id=1, default_role=NS(id=1))
    forum, thread = Forum(guild), Thread(guild)
    forum.archives = []
    guild.active_threads = AsyncMock(return_value=[thread])
    async def fetch(cid):
        return {10: forum, 100: thread}[cid]
    bot = NS(intents=NS(message_content=True), user=NS(id=500), fetch_channel=AsyncMock(side_effect=fetch))
    monkeypatch.setattr(core, 'bot', bot)
    monkeypatch.setattr(bridge.discord, 'ForumChannel', Forum)
    monkeypatch.setattr(bridge.discord, 'Thread', Thread)
    return forum, thread, bot


def request(report):
    return dict(schema=1, id='a'*32, guild_id='1', forum_id='10', thread_id='100',
                report_revision=report['revision'], markdown='# Finding\nSuspected cause; not reproduced.',
                created_at=time.time(), expires_at=report['expires_at'])


def prepare(env):
    report = asyncio.run(bridge.export_thread(env[1], 'internal'))
    snapshot = dict(schema=2, threads=[report])
    bridge._snapshot_index = snapshot
    return request(report), snapshot, dict(requests={}, threads={})


def test_no_intent_exports_metadata_only(env):
    env[2].intents.message_content = False
    async def fail(**kwargs):
        raise AssertionError('History should not be fetched')
        yield
    env[1].history = fail
    result = asyncio.run(bridge.export_thread(env[1], 'internal'))
    assert not result['content_available']
    assert result['messages'] == [] and result['title']


def test_history_includes_starter_and_marks_truncation(env, monkeypatch):
    monkeypatch.setitem(core.config, 'BugReviewMessagesPerThread', 1)
    report = asyncio.run(bridge.export_thread(env[1], 'internal'))
    assert report['history_truncated']
    assert [m['id'] for m in report['messages']] == ['100', '102']


def test_export_skips_own_suggestions_and_changes_revision_on_edit(env):
    report = asyncio.run(bridge.export_thread(env[1], 'internal'))
    env[1].messages.insert(0, message(103, author=500))
    assert asyncio.run(bridge.export_thread(env[1], 'internal'))['revision'] == report['revision']
    env[1].messages[1].content = 'Still broken'
    assert asyncio.run(bridge.export_thread(env[1], 'internal'))['revision'] != report['revision']


@pytest.mark.parametrize('change', [dict(forum_id='20'), dict(guild_id='2'), dict(id='../bad'),
                                  dict(markdown=''), dict(markdown='x'*65537), dict(report_revision='bad')])
def test_invalid_requests_rejected_before_discord(env, change):
    req, snap, state = prepare(env)
    req.update(change)
    with pytest.raises(ValueError):
        asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    env[2].fetch_channel.assert_not_awaited()


@pytest.mark.parametrize('field,value', [('parent_id', 20), ('locked', True), ('archived', True)])
def test_destination_is_revalidated(env, field, value):
    req, snap, state = prepare(env)
    setattr(env[1], field, value)
    with pytest.raises(ValueError):
        asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    env[1].send.assert_not_awaited()


def test_public_visibility_rejected(env):
    req, snap, state = prepare(env)
    env[0].visible = True
    with pytest.raises(ValueError, match='@everyone'):
        asyncio.run(bridge.publish(req, 'a'*32, snap, state))


def test_stale_live_evidence_rejected(env):
    req, snap, state = prepare(env)
    env[1].messages[0].content = 'New information'
    with pytest.raises(ValueError, match='changed'):
        asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    env[1].send.assert_not_awaited()


def test_post_and_deduplicate_and_update(env):
    req, snap, state = prepare(env)
    first = asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    assert first['status'] == 'posted'
    options = env[1].send.call_args.kwargs
    assert options['allowed_mentions'].everyone is False
    assert options['file'].filename == 'suggested-fix.md'
    reply = NS(id=999, author=NS(id=500), edit=AsyncMock())
    original = env[1].fetch_message
    async def fetch(mid):
        return reply if mid == 999 else await original(mid)
    env[1].fetch_message = fetch
    assert asyncio.run(bridge.publish(req, 'a'*32, snap, state))['status'] == 'unchanged'
    env[1].send.assert_awaited_once()
    req['markdown'] += '\nUpdated validation.'
    assert asyncio.run(bridge.publish(req, 'a'*32, snap, state))['status'] == 'posted'
    reply.edit.assert_awaited_once()
    env[1].send.assert_awaited_once()


def test_disabled_posting_does_not_consume_queue(env, monkeypatch):
    monkeypatch.setitem(core.config, 'BugReviewPostingEnabled', False)
    assert asyncio.run(bridge.submit_request({})) == {"status":"rejected", "reason":"Posting disabled"}
    env[2].fetch_channel.assert_not_awaited()


def test_claim_survives_uncertain_send_without_persisting_markdown(env):
    req, snap, state = prepare(env)
    path = bridge.root()
    async def failed_send(*a, **kw):
        assert bridge.read_json(path/'state.json')['requests']['a'*32]['status'] == 'uncertain'
        raise TimeoutError()
    env[1].send.side_effect = failed_send
    receipt = asyncio.run(bridge.submit_request(req))
    assert receipt['status'] == 'uncertain'
    assert asyncio.run(bridge.submit_request(req)) == receipt
    env[1].send.assert_awaited_once()
    assert not (path/'outbox').exists()
    assert all(b'Suspected cause' not in p.read_bytes() for p in path.rglob('*') if p.is_file())


def test_restart_after_success_does_not_repost(env):
    req, snap, state = prepare(env)
    receipt = asyncio.run(bridge.submit_request(req))
    assert receipt['status'] == 'posted'
    assert asyncio.run(bridge.submit_request(req)) == receipt
    env[1].send.assert_awaited_once()


def test_forum_errors_visible_and_archived_threads_included(env, monkeypatch):
    archived = Thread(env[1].guild)
    archived.id = 200
    archived.messages = [message(200)]
    archived.archived = True
    env[0].archives = [archived]
    snapshot = asyncio.run(bridge.export_once())
    assert [r['id'] for r in snapshot['threads']] == ['100', '200']
    assert snapshot['errors'] == [{'forum_id': '20', 'error': 'read_failed'}]


def test_overlapping_forums_fail_closed(env, monkeypatch):
    monkeypatch.setitem(core.config, 'BugReviewPublicForumIDs', [10])
    with pytest.raises(ValueError):
        bridge.settings()

@pytest.mark.parametrize('flag', ['false', 1, [], None])
def test_non_boolean_posting_flag_stays_disabled(env, monkeypatch, flag):
    monkeypatch.setitem(core.config, 'BugReviewPostingEnabled', flag)
    asyncio.run(bridge.submit_request({}))
    env[2].fetch_channel.assert_not_awaited()


def test_own_reply_does_not_displace_full_history(env, monkeypatch):
    monkeypatch.setitem(core.config, 'BugReviewMessagesPerThread', 1)
    before = asyncio.run(bridge.export_thread(env[1], 'internal'))
    env[1].messages.insert(0, message(103, author=500))
    after = asyncio.run(bridge.export_thread(env[1], 'internal'))
    assert before['revision'] == after['revision']
    assert [m['id'] for m in after['messages']] == ['100', '102']


def test_legacy_plaintext_queue_is_removed_and_never_published(env):
    req, snap, state = prepare(env)
    path = bridge.root()
    (path/'outbox').mkdir()
    bridge.write_json(path/'reports.json', snap)
    bridge.write_json(path/'outbox'/('a'*32+'.json'), req)
    bridge.purge_server(path)
    assert not (path/'reports.json').exists()
    assert not list((path/'outbox').iterdir())
    env[1].send.assert_not_awaited()


def test_deleted_previous_reply_not_reported_unchanged(env):
    req, snap, state = prepare(env)
    asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    # The fake's missing message lookup raises StopIteration; this must not
    # short-circuit to an 'unchanged' success based only on the old digest.
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.publish(req, 'a'*32, snap, state))
    env[1].send.assert_awaited_once()


def test_both_bridge_flags_default_disabled():
    import json
    from pathlib import Path
    example = json.loads((Path(__file__).parents[1]/'Config.example.json').read_text(encoding='utf-8'))
    assert example['BugReviewEnabled'] is False
    assert example['BugReviewPostingEnabled'] is False
    assert example['BugReviewInternalForumIDs'] == example['BugReviewPublicForumIDs'] == []


def test_cdn_signature_refresh_is_not_changed_evidence(env):
    req, snapshot, state = prepare(env)
    report = snapshot['threads'][0]
    report['messages'][0]['attachments'] = [{'filename': 'bug.png', 'size': 123,
        'url': 'https://cdn.discordapp.com/attachments/1/2/bug.png?ex=old&is=old&hm=old'}]
    before = bridge.revision(report)
    report['messages'][0]['attachments'][0]['url'] = 'https://cdn.discordapp.com/attachments/1/2/bug.png?ex=new&is=new&hm=new'
    assert bridge.revision(report) == before
    report['messages'][0]['attachments'][0]['filename'] = 'different.png'
    assert bridge.revision(report) != before


@pytest.mark.parametrize('shared', [False, True, 'false'])
def test_export_file_modes_keep_state_private(env, monkeypatch, tmp_path, shared):
    from pathlib import Path
    monkeypatch.setitem(core.config, 'BugReviewSharedAccess', shared)
    seen = {}
    original = Path.chmod
    def chmod(path, mode, **kwargs):
        seen[str(path)] = mode
        return original(path, mode, **kwargs)
    monkeypatch.setattr(Path, 'chmod', chmod)
    path = bridge.root()
    for destination in (path/'reports.enc.json', path/'state.json', path/'receipts'/'a.json'):
        bridge.write_json(destination, {})
    assert seen[str(path/'reports.enc.tmp')] == (0o640 if shared is True else 0o600)
    assert seen[str(path/'receipts'/'a.tmp')] == (0o640 if shared is True else 0o600)
    assert seen[str(path/'state.tmp')] == 0o600
    if shared is True:
        assert seen[str(path)] == 0o2750
        assert seen[str(path/'receipts')] == 0o2750


def test_old_starter_and_recently_edited_old_message_are_excluded(env):
    old, edited, new = env[1].messages[2], env[1].messages[1], env[1].messages[0]
    old.created_at = datetime.now(timezone.utc)-timedelta(days=31)
    edited.created_at = datetime.now(timezone.utc)-timedelta(days=31)
    edited.edited_at = datetime.now(timezone.utc)
    report = asyncio.run(bridge.export_thread(env[1], 'internal'))
    assert [m['id'] for m in report['messages']] == [str(new.id)]
    assert report['expires_at'] == new.created_at.timestamp()+bridge.WINDOW


def test_empty_old_thread_is_metadata_only_and_disk_is_encrypted(env, keys):
    for m in env[1].messages:
        m.created_at = datetime.now(timezone.utc)-timedelta(days=31)
    snapshot = asyncio.run(bridge.export_once())
    assert snapshot['threads'] == []
    assert snapshot['metadata_threads'][0]['id'] == '100'
    assert 'messages' not in snapshot['metadata_threads'][0]
    encrypted = bridge.root()/'reports.enc.json'
    assert 'Loading regression' not in encrypted.read_text(encoding='utf-8')
    assert review_crypto.unseal(bridge.read_json(encrypted), keys[0]) == snapshot
    assert not (bridge.root()/'reports.json').exists()


def test_encrypted_export_expiry_not_refreshed_by_new_scan(env, keys):
    oldest = datetime.now(timezone.utc)-timedelta(days=29)
    env[1].messages[1].created_at = oldest
    first = asyncio.run(bridge.export_once())
    second = asyncio.run(bridge.export_once())
    assert first['expires_at'] == second['expires_at'] == oldest.timestamp()+bridge.WINDOW
    plain = review_crypto.unseal(bridge.read_json(bridge.root()/'reports.enc.json'), keys[0])
    assert plain['threads'][0]['messages']
    assert b'Report 101' not in (bridge.root()/'reports.enc.json').read_bytes()


def test_cleanup_expires_ciphertext_even_with_disabled_feature(env, monkeypatch):
    monkeypatch.setitem(core.config, 'BugReviewEnabled', False)
    p=bridge.root()/'reports.enc.json'
    bridge.write_json(p, {'expires_at':time.time()-1})
    assert bridge.purge_server(bridge.root()) == 1
    assert not p.exists()


def test_expired_submission_rejected(env):
    req, snap, state = prepare(env)
    req['expires_at'] = time.time()-1
    assert asyncio.run(bridge.submit_request(req))['status'] == 'rejected'
    env[1].send.assert_not_awaited()


def test_invalid_config_logs_once_until_config_changes(env, monkeypatch, caplog):
    monkeypatch.setitem(core.config, 'BugReviewGuildID', 0)
    env[2].wait_until_ready=AsyncMock()
    count=0
    env[2].is_closed=lambda:count>=4
    async def sleep(_):
        nonlocal count
        count+=1
        if count == 2:
            core.config['BugReviewGuildID']=-1
            core.config['BugReviewInternalForumIDs']=[]
    monkeypatch.setattr(bridge.asyncio, 'sleep', sleep)
    asyncio.run(bridge.loop())
    assert sum('Bug review unavailable' in r.message for r in caplog.records) == 2


@pytest.mark.skipif(os.name=='nt', reason='Production submission socket is POSIX-only')
def test_unix_submission_socket_roundtrip(env):
    req, snap, state=prepare(env)
    async def run():
        bridge._submit_lock=None
        server=await bridge.start_listener()
        try:
            reader,writer=await asyncio.open_unix_connection(str(bridge.root()/'bridge.sock'))
            writer.write(json.dumps(req).encode()+b'\n')
            await writer.drain()
            result=json.loads(await reader.readline())
            writer.close()
            await writer.wait_closed()
            return result
        finally:
            server.close()
            await server.wait_closed()
    assert asyncio.run(run())['status']=='posted'
    env[1].send.assert_awaited_once()


def test_server_cleanup_uses_configured_spool(tmp_path):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('cleanup_helper', Path(__file__).parents[1]/'tools'/'bug_review_cleanup.py')
    helper=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    custom=tmp_path/'custom-spool'
    custom.mkdir()
    (custom/'reports.enc.json').write_text(json.dumps({'expires_at':time.time()-1}))
    config=tmp_path/'private-config.json'
    config.write_text(json.dumps({'BugReviewDirectory':str(custom), 'DiscordToken':'not-used'}))
    assert helper.resolve_directory(config)==custom
    assert helper.purge_server(helper.resolve_directory(config))==1
    assert not (custom/'reports.enc.json').exists()


def test_encrypted_export_client_draft_and_inmemory_publish_roundtrip(env, keys, tmp_path):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('privacy_client_integration', Path(__file__).parents[1]/'tools'/'bug_review.py')
    client=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    old=Thread(env[1].guild)
    old.id=200
    old.messages=[message(200)]
    old.messages[0].created_at=datetime.now(timezone.utc)-timedelta(days=31)
    env[0].archives=[old]
    asyncio.run(bridge.export_once())
    config={'local_dir':tmp_path/'workstation', 'private_key':keys[0], 'public_key':keys[1],
            'encrypted_drive_confirmed':True}
    config['local_dir'].mkdir()
    (config['local_dir']/client.SNAPSHOT).write_bytes((bridge.root()/'reports.enc.json').read_bytes())
    snapshot=client.snapshot(config)
    assert len(client.threads(snapshot))==2
    draft=client.create_draft(config,snapshot,'100')
    draft.write_text('# Finding\nStatic analysis only; original text not quoted.',encoding='utf-8')
    request=client.build_request(snapshot,'100',draft,config['local_dir'],client._ledger(config['local_dir']))
    saved=client.save_request(config,request)
    assert b'Static analysis only' not in saved.read_bytes()
    assert review_crypto.unseal(json.loads(saved.read_text(encoding='utf-8')),keys[0])==request
    receipt=asyncio.run(bridge.submit_request(request))
    assert receipt['status']=='posted'
    assert all('messages' not in row for row in bridge._snapshot_index['threads'])
    assert not (bridge.root()/'outbox').exists()
    client.cleanup(config,now=request['expires_at']+1)
    assert not saved.exists() and not draft.exists()
    assert not (config['local_dir']/client.SNAPSHOT).exists()


@pytest.mark.skipif(os.name=='nt', reason='Production SSH forwarding socket is POSIX-only')
def test_ssh_helper_forwards_unicode_stdin_without_files(env):
    from pathlib import Path
    import sys
    req,snapshot,state=prepare(env)
    req['markdown']='# Finding\nUnicode: 🐉 åäö 日本語'
    helper=Path(__file__).parents[1]/'tools'/'bug_review_send.py'
    async def run():
        bridge._submit_lock=None
        server=await bridge.start_listener()
        try:
            proc=await asyncio.create_subprocess_exec(sys.executable,str(helper),str(bridge.root()/'bridge.sock'),
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            out,err=await proc.communicate(json.dumps(req,ensure_ascii=False).encode('utf-8'))
            assert proc.returncode==0,err.decode()
            return json.loads(out)
        finally:
            server.close()
            await server.wait_closed()
    assert asyncio.run(run())['status']=='posted'
    assert not (bridge.root()/'outbox').exists()
    assert all(b'Unicode:' not in p.read_bytes() for p in bridge.root().rglob('*') if p.is_file())


def test_created_at_boundary_and_future_timestamps(env, monkeypatch):
    actual=datetime.now(timezone.utc)
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return actual
    monkeypatch.setattr(bridge,'datetime',FixedDatetime)
    env[1].messages[0].created_at=actual-timedelta(days=30)
    env[1].messages[1].created_at=actual+timedelta(seconds=1)
    env[1].messages[2].created_at=actual-timedelta(days=30)+timedelta(seconds=1)
    report=asyncio.run(bridge.export_thread(env[1],'internal'))
    assert [m['id'] for m in report['messages']]==['100']


# ---- Closed beta announcements (op "announce") ----

import sqlite3
from unittest.mock import MagicMock

from barnabus import closed_beta, db


class TextChannel:
    def __init__(self, cid, guild):
        self.id, self.guild = cid, guild
        self.send = AsyncMock(return_value=NS(id=98765))


@pytest.fixture
def beta(monkeypatch, tmp_path):
    for k, v in dict(ClosedBetaAnnounceEnabled=True, ClosedBetaGuildID=1, ClosedBetaChannelIDs=['300'],
                     BugReviewEnabled=False, BugReviewPostingEnabled=False, BugReviewGuildID=0,
                     BugReviewInternalForumIDs=[], BugReviewPublicForumIDs=[], BugReviewPublicKeyPath='',
                     BugReviewDirectory=str(tmp_path/'spool'), EnableMessageContentIntent=False).items():
        monkeypatch.setitem(core.config, k, v)
    monkeypatch.setitem(core.config, 'DatabasePath', str(tmp_path/'bot.db'))
    monkeypatch.setattr(db, '_db', None)
    guild = NS(id=1, default_role=NS(id=1))
    channel, forum = TextChannel(300, guild), Forum(guild)
    async def fetch(cid):
        return {300: channel, 10: forum}[cid]
    bot = NS(intents=NS(message_content=False), user=NS(id=500), fetch_channel=AsyncMock(side_effect=fetch))
    monkeypatch.setattr(core, 'bot', bot)
    monkeypatch.setattr(closed_beta.discord, 'TextChannel', TextChannel)
    monkeypatch.setattr(closed_beta, 'AUTHORIZED_CHANNEL_ID', 300)
    monkeypatch.setattr(bridge.discord, 'ForumChannel', Forum)
    yield channel, bot, tmp_path
    if db._db is not None:
        db._db.close()


def note(build='12345', text='Fixed a save loading issue.', **change):
    req = dict(schema=1, op='announce', branch='closedbeta', build_id=build, id='wi-cb-' + build, text=text)
    req.update(change)
    return req


def restart_db():
    db._db.close()
    db._db = None


def test_announce_posts_once_with_review_export_disabled(beta):
    channel, bot, _ = beta
    receipt = asyncio.run(bridge.handle_request(note()))
    assert receipt == {'status': 'posted', 'id': 'wi-cb-12345', 'message_id': '98765'}
    channel.send.assert_awaited_once()
    args, kwargs = channel.send.call_args
    assert args == ('Fixed a save loading issue.',)
    mentions = kwargs['allowed_mentions']
    assert not mentions.everyone and not mentions.users and not mentions.roles and not mentions.replied_user
    assert kwargs['suppress_embeds'] is True and kwargs['nonce'] == 'wi-cb-12345'
    assert set(kwargs) == {'allowed_mentions', 'suppress_embeds', 'nonce'}
    bot.fetch_channel.assert_awaited_once_with(300)


def test_announce_replay_returns_saved_receipt_and_rejects_changed_text(beta):
    first = asyncio.run(bridge.handle_request(note()))
    assert asyncio.run(bridge.handle_request(note())) == first
    changed = asyncio.run(bridge.handle_request(note(text='Different text.')))
    assert changed['status'] == 'rejected' and 'different text' in changed['reason']
    restart_db()
    assert asyncio.run(bridge.handle_request(note())) == first
    beta[0].send.assert_awaited_once()


def test_announce_interrupted_after_claim_stays_uncertain_across_restart(beta):
    assert db.claim_announcement('wi-cb-12345', closed_beta.hashlib.sha256(b'Fixed a save loading issue.').hexdigest())
    restart_db()  # the process died between the claim and the send
    receipt = asyncio.run(bridge.handle_request(note()))
    assert receipt['status'] == 'uncertain' and receipt['id'] == 'wi-cb-12345'
    beta[0].send.assert_not_awaited()


def test_announce_send_failure_is_uncertain_and_never_resent(beta):
    beta[0].send.side_effect = TimeoutError()
    receipt = asyncio.run(bridge.handle_request(note()))
    assert receipt['status'] == 'uncertain'
    assert db.get_announcement('wi-cb-12345')['status'] == 'uncertain'
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'uncertain'
    beta[0].send.assert_awaited_once()


def test_announce_concurrent_replay_sends_once(beta, monkeypatch):
    channel, bot, _ = beta
    async def slow_fetch(cid):
        await asyncio.sleep(0)  # both requests pass the first lookup before either claims
        return channel
    bot.fetch_channel.side_effect = slow_fetch
    claims = []
    original = db.claim_announcement
    monkeypatch.setattr(db, 'claim_announcement', lambda *a: claims.append(original(*a)) or claims[-1])
    async def run():
        return await asyncio.gather(closed_beta.announce(note()), closed_beta.announce(note()))
    receipts = asyncio.run(run())
    assert claims == [True, False]
    channel.send.assert_awaited_once()
    assert [r['status'] for r in receipts] == ['posted', 'posted']


def test_announce_storage_failure_fails_closed(beta, monkeypatch):
    def broken():
        raise sqlite3.OperationalError('disk I/O error')
    monkeypatch.setattr(db, 'get_db', broken)
    receipt = asyncio.run(bridge.handle_request(note()))
    assert receipt['status'] == 'rejected'
    beta[0].send.assert_not_awaited()


def test_announce_unrecorded_post_is_uncertain(beta, monkeypatch):
    def broken(*a):
        raise sqlite3.OperationalError('disk full')
    monkeypatch.setattr(db, 'finish_announcement', broken)
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'uncertain'
    # The claim remains uncertain; a replay must not post again.
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'uncertain'
    beta[0].send.assert_awaited_once()


@pytest.mark.parametrize('change', [
    dict(channel_id='301'), dict(guild_id='2'), dict(schema=True), dict(schema='1'), dict(schema=2),
    dict(op='Announce'), dict(branch='openbeta'), dict(branch='default'), dict(branch='ClosedBeta'),
    dict(build_id='0', id='wi-cb-0'), dict(build_id='012', id='wi-cb-012'), dict(build_id='1'*19, id='wi-cb-'+'1'*19),
    dict(build_id=' 12', id='wi-cb- 12'), dict(build_id='12\n', id='wi-cb-12\n'), dict(build_id='١٢', id='wi-cb-١٢'),
    dict(build_id=12345), dict(id='wi-cb-12346'), dict(id='12345'), dict(text=''), dict(text=' \n\t'),
    dict(text=None), dict(text='Ping @everyone'), dict(text='hi @HERE'), dict(text='testers <@&123>'),
    dict(text='a'*2001), dict(text='\U0001F600'*1001), dict(text='bad \ud800 surrogate')])
def test_invalid_announcements_rejected_before_discord(beta, change):
    receipt = asyncio.run(bridge.handle_request(note(**change)))
    assert receipt['status'] == 'rejected'
    beta[1].fetch_channel.assert_not_awaited()
    assert db.get_announcement('wi-cb-12345') is None


def test_missing_announcement_field_rejected(beta):
    req = note()
    del req['text']
    assert asyncio.run(bridge.handle_request(req))['status'] == 'rejected'
    beta[1].fetch_channel.assert_not_awaited()


@pytest.mark.parametrize('text', ['a'*2000, '\U0001F600'*1000, 'åäö 日本語 🐉 <@42> fine'])
def test_announcement_unicode_limit_counts_utf16_units(beta, text):
    assert asyncio.run(bridge.handle_request(note(text=text)))['status'] == 'posted'
    assert beta[0].send.call_args.args == (text,)


def test_maximum_build_id_accepted(beta):
    assert asyncio.run(bridge.handle_request(note(build='9'*18)))['id'] == 'wi-cb-' + '9'*18


@pytest.mark.parametrize('key,value', [
    ('ClosedBetaAnnounceEnabled', False), ('ClosedBetaAnnounceEnabled', 'true'), ('ClosedBetaAnnounceEnabled', 1),
    ('ClosedBetaGuildID', 0), ('ClosedBetaGuildID', -1), ('ClosedBetaGuildID', True), ('ClosedBetaGuildID', 'x'),
    ('ClosedBetaChannelIDs', []), ('ClosedBetaChannelIDs', ['300', '301']), ('ClosedBetaChannelIDs', '300'),
    ('ClosedBetaChannelIDs', [True]), ('ClosedBetaChannelIDs', ['0300']), ('ClosedBetaChannelIDs', [None])])
def test_announce_settings_fail_closed(beta, monkeypatch, key, value):
    monkeypatch.setitem(core.config, key, value)
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'rejected'
    beta[1].fetch_channel.assert_not_awaited()


@pytest.mark.parametrize('target', ['forum', 'other_guild', 'other_id'])
def test_announce_invalid_target_rejected_without_claim(beta, monkeypatch, target):
    channel, bot, _ = beta
    if target == 'forum':
        monkeypatch.setitem(core.config, 'ClosedBetaChannelIDs', [10])
    elif target == 'other_guild':
        channel.guild = NS(id=2)
    else:
        channel.id = 301
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'rejected'
    channel.send.assert_not_awaited()
    assert db.get_announcement('wi-cb-12345') is None


def test_announce_rechecks_settings_after_channel_lookup(beta, monkeypatch):
    channel, bot, _ = beta
    async def fetch(cid):
        core.config['ClosedBetaAnnounceEnabled'] = False  # disabled during the lookup
        return channel
    bot.fetch_channel.side_effect = fetch
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'rejected'
    channel.send.assert_not_awaited()
    assert db.get_announcement('wi-cb-12345') is None


def test_unknown_operation_and_legacy_review_gates(beta):
    assert asyncio.run(bridge.handle_request(note(op='review'))) == {'status': 'rejected', 'reason': 'Unknown operation'}
    assert asyncio.run(bridge.handle_request({'op': None})) == {'status': 'rejected', 'reason': 'Unknown operation'}
    # Without "op" the request is a review submission and keeps its gates, even
    # when announcements are on: posting stays disabled.
    legacy = {k: v for k, v in note().items() if k != 'op'}
    assert asyncio.run(bridge.handle_request(legacy)) == {'status': 'rejected', 'reason': 'Posting disabled'}
    beta[1].fetch_channel.assert_not_awaited()


def test_announcement_text_never_stored_or_logged(beta, caplog):
    caplog.set_level('DEBUG')
    secret = 'Tester note with a distinctive phrase'
    beta[0].send.side_effect = [TimeoutError()]
    asyncio.run(bridge.handle_request(note(build='777', text=secret)))
    asyncio.run(bridge.handle_request(note(build='778', text=secret)))
    restart_db()
    assert all(secret.encode() not in p.read_bytes() for p in beta[2].rglob('*') if p.is_file())
    assert all(secret not in r.getMessage() for r in caplog.records)


def test_closed_beta_defaults_disabled():
    from pathlib import Path
    example = json.loads((Path(__file__).parents[1]/'Config.example.json').read_text(encoding='utf-8'))
    assert example['ClosedBetaAnnounceEnabled'] is False
    assert example['ClosedBetaGuildID'] == 0
    assert example['ClosedBetaChannelIDs'] == []


class FakeServer:
    def __init__(self):
        self.close = MagicMock()
        self.wait_closed = AsyncMock()


def run_loop(monkeypatch, steps, export=None):
    """Run bridge.loop for len(steps) iterations; steps[i](config) runs after iteration i."""
    servers = []
    async def start():
        servers.append(FakeServer())
        return servers[-1]
    monkeypatch.setattr(bridge, 'sockets_supported', lambda: True)
    monkeypatch.setattr(bridge, 'start_listener', start)
    if export is not None:
        monkeypatch.setattr(bridge, 'export_once', export)
    count = 0
    core.bot.wait_until_ready = AsyncMock()
    core.bot.is_closed = lambda: count >= len(steps)
    async def sleep(_):
        nonlocal count
        steps[count](core.config)
        count += 1
    monkeypatch.setattr(bridge.asyncio, 'sleep', sleep)
    asyncio.run(bridge.loop())
    return servers


def keep(config):
    pass


def test_loop_listens_for_announcements_without_export_intent_or_keys(beta, monkeypatch):
    export = AsyncMock()
    servers = run_loop(monkeypatch, [keep, keep, keep], export)
    assert len(servers) == 1
    export.assert_not_awaited()
    servers[0].close.assert_called_once()  # closed only on shutdown


def test_loop_stays_closed_when_both_flags_off(beta, monkeypatch):
    monkeypatch.setitem(core.config, 'ClosedBetaAnnounceEnabled', 'true')
    assert run_loop(monkeypatch, [keep, keep]) == []


def test_loop_listener_survives_failed_export(beta, monkeypatch, caplog):
    monkeypatch.setitem(core.config, 'BugReviewEnabled', True)
    monkeypatch.setitem(core.config, 'BugReviewGuildID', 1)
    monkeypatch.setitem(core.config, 'BugReviewInternalForumIDs', [10])
    monkeypatch.setitem(core.config, 'BugReviewPublicForumIDs', [20])  # no public key: export fails
    servers = run_loop(monkeypatch, [keep, keep])
    assert len(servers) == 1
    assert sum('Bug review unavailable' in r.message for r in caplog.records) == 1


def test_loop_reload_closes_reopens_and_rebinds(beta, monkeypatch, tmp_path):
    def off(c): c['ClosedBetaAnnounceEnabled'] = False
    def on(c): c['ClosedBetaAnnounceEnabled'] = True
    def move(c): c['BugReviewDirectory'] = str(tmp_path/'moved')
    def share(c): c['BugReviewSharedAccess'] = True
    def review_only(c): c.update(ClosedBetaAnnounceEnabled=False, BugReviewEnabled=True, BugReviewGuildID=1,
                                 BugReviewInternalForumIDs=[10], BugReviewPublicForumIDs=[20])
    export = AsyncMock()
    servers = run_loop(monkeypatch, [off, keep, on, move, share, review_only, keep], export)
    # open, closed by "off", reopened by "on", rebound by directory, rebound by access;
    # review alone keeps the last socket open.
    assert len(servers) == 4
    assert all(s.close.call_count == 1 for s in servers)
    export.assert_awaited()


@pytest.mark.skipif(os.name=='nt', reason='Production submission socket is POSIX-only')
def test_unix_socket_announce_roundtrip_with_review_disabled(beta):
    async def run():
        bridge._submit_lock=None
        server=await bridge.start_listener()
        try:
            reader,writer=await asyncio.open_unix_connection(str(bridge.root()/'bridge.sock'))
            writer.write(json.dumps(note(), ensure_ascii=False).encode()+b'\n')
            await writer.drain()
            result=json.loads(await reader.readline())
            writer.close()
            await writer.wait_closed()
            return result
        finally:
            server.close()
            await server.wait_closed()
    assert asyncio.run(run())=={'status':'posted','id':'wi-cb-12345','message_id':'98765'}
    beta[0].send.assert_awaited_once()


@pytest.mark.skipif(os.name=='nt', reason='Production SSH forwarding socket is POSIX-only')
def test_ssh_helper_forwards_unicode_announcement(beta):
    from pathlib import Path
    import sys
    text='Fixed: 🐉 åäö 日本語'
    helper=Path(__file__).parents[1]/'tools'/'bug_review_send.py'
    async def run():
        bridge._submit_lock=None
        server=await bridge.start_listener()
        try:
            proc=await asyncio.create_subprocess_exec(sys.executable,str(helper),str(bridge.root()/'bridge.sock'),
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            out,err=await proc.communicate(json.dumps(note(text=text),ensure_ascii=False).encode('utf-8'))
            assert proc.returncode==0,err.decode()
            return json.loads(out)
        finally:
            server.close()
            await server.wait_closed()
    assert asyncio.run(run())['status']=='posted'
    assert beta[0].send.call_args.args==(text,)


def test_announce_refuses_any_channel_but_the_authorised_one(beta, monkeypatch):
    monkeypatch.setattr(closed_beta, 'AUTHORIZED_CHANNEL_ID', 1239859616561500221)
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'rejected'
    beta[1].fetch_channel.assert_not_awaited()


def test_authorised_channel_is_the_owners():
    assert closed_beta.AUTHORIZED_CHANNEL_ID == 1239859616561500221


@pytest.mark.parametrize('status,expected', [(403, 'rejected'), (404, 'rejected'), (400, 'rejected'),
                                             (429, 'uncertain'), (500, 'uncertain')])
def test_announce_discord_refusal_releases_claim(beta, status, expected):
    channel = beta[0]
    resp = NS(status=status, reason='x')
    exc = {403: closed_beta.discord.Forbidden, 404: closed_beta.discord.NotFound}.get(status, closed_beta.discord.HTTPException)(resp, 'x')
    channel.send.side_effect = exc
    assert asyncio.run(bridge.handle_request(note()))['status'] == expected
    if expected == 'rejected':
        assert db.get_announcement('wi-cb-12345') is None
        channel.send.side_effect = None
        assert asyncio.run(bridge.handle_request(note()))['status'] == 'posted'
    else:
        assert db.get_announcement('wi-cb-12345')['status'] == 'uncertain'


# ---- Open beta announcements: same op, own switch, own channel, own ID prefix ----

@pytest.fixture
def both(beta, monkeypatch):
    """Closed beta on channel 300 and open beta on channel 400, both enabled."""
    closed, bot, tmp_path = beta
    opened = TextChannel(400, closed.guild)
    opened.send = AsyncMock(return_value=NS(id=43210))
    async def fetch(cid):
        return {300: closed, 400: opened}[cid]
    bot.fetch_channel.side_effect = fetch
    monkeypatch.setattr(closed_beta, 'OPEN_BETA_CHANNEL_ID', 400)
    for k, v in dict(OpenBetaAnnounceEnabled=True, OpenBetaGuildID=1, OpenBetaChannelIDs=['400']).items():
        monkeypatch.setitem(core.config, k, v)
    return closed, opened, bot


def open_note(build='12345', **change):
    return note(build, **{'branch': 'openbeta', 'id': 'wi-ob-' + build, **change})


def test_open_beta_posts_once_in_its_own_channel(both):
    closed, opened, bot = both
    expected = {'status': 'posted', 'id': 'wi-ob-12345', 'message_id': '43210'}
    assert asyncio.run(bridge.handle_request(open_note())) == expected
    restart_db()
    assert asyncio.run(bridge.handle_request(open_note())) == expected
    assert asyncio.run(bridge.handle_request(open_note(text='Other text')))['status'] == 'rejected'
    opened.send.assert_awaited_once()
    assert opened.send.call_args.kwargs['nonce'] == 'wi-ob-12345'
    assert not opened.send.call_args.kwargs['allowed_mentions'].everyone
    closed.send.assert_not_awaited()
    bot.fetch_channel.assert_awaited_once_with(400)


def test_both_branches_keep_separate_records_and_channels(both):
    closed, opened, _ = both
    assert asyncio.run(bridge.handle_request(note()))['id'] == 'wi-cb-12345'
    assert asyncio.run(bridge.handle_request(open_note()))['id'] == 'wi-ob-12345'
    closed.send.assert_awaited_once()
    opened.send.assert_awaited_once()
    assert db.get_announcement('wi-cb-12345')['message_id'] == '98765'
    assert db.get_announcement('wi-ob-12345')['message_id'] == '43210'


@pytest.mark.parametrize('change', [
    dict(id='wi-cb-12345'), dict(branch='closedbeta'), dict(branch='OpenBeta'), dict(branch='default'), dict(branch=['openbeta']),
    dict(branch=None), dict(channel_id='300'), dict(id='wi-ob-12346'), dict(text='Ping @everyone'), dict(text='<@&1>'),
    dict(text='a'*2001), dict(text='  ')])
def test_open_beta_invalid_requests_reach_no_channel(both, change):
    closed, opened, bot = both
    assert asyncio.run(bridge.handle_request(open_note(**change)))['status'] == 'rejected'
    bot.fetch_channel.assert_not_awaited()
    assert db.get_announcement('wi-ob-12345') is None and db.get_announcement('wi-cb-12345') is None


@pytest.mark.parametrize('key,value', [
    ('OpenBetaAnnounceEnabled', False), ('OpenBetaAnnounceEnabled', 'true'), ('OpenBetaAnnounceEnabled', 1),
    ('OpenBetaGuildID', 0), ('OpenBetaGuildID', None), ('OpenBetaChannelIDs', []), ('OpenBetaChannelIDs', None),
    ('OpenBetaChannelIDs', ['300']), ('OpenBetaChannelIDs', ['400', '300']), ('OpenBetaChannelIDs', '400')])
def test_open_beta_settings_fail_closed_and_leave_closed_beta_working(both, monkeypatch, key, value):
    closed, opened, _ = both
    monkeypatch.setitem(core.config, key, value)
    assert asyncio.run(bridge.handle_request(open_note()))['status'] == 'rejected'
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'posted'
    opened.send.assert_not_awaited()
    closed.send.assert_awaited_once()


def test_swapped_channels_are_refused_on_both_branches(both, monkeypatch):
    closed, opened, bot = both
    monkeypatch.setitem(core.config, 'ClosedBetaChannelIDs', ['400'])
    monkeypatch.setitem(core.config, 'OpenBetaChannelIDs', ['300'])
    for request in (note(), open_note()):
        assert asyncio.run(bridge.handle_request(request))['status'] == 'rejected'
    bot.fetch_channel.assert_not_awaited()


def test_open_beta_alone_does_not_open_closed_beta(both, monkeypatch):
    monkeypatch.setitem(core.config, 'ClosedBetaAnnounceEnabled', False)
    assert asyncio.run(bridge.handle_request(note()))['status'] == 'rejected'
    assert asyncio.run(bridge.handle_request(open_note()))['status'] == 'posted'
    both[0].send.assert_not_awaited()


def test_open_beta_switched_off_during_lookup_is_not_posted(both):
    closed, opened, bot = both
    async def fetch(cid):
        core.config['OpenBetaAnnounceEnabled'] = False
        return opened
    bot.fetch_channel.side_effect = fetch
    assert asyncio.run(bridge.handle_request(open_note()))['status'] == 'rejected'
    opened.send.assert_not_awaited()


def test_loop_listens_for_open_beta_alone(beta, monkeypatch):
    monkeypatch.setitem(core.config, 'ClosedBetaAnnounceEnabled', False)
    monkeypatch.setitem(core.config, 'OpenBetaAnnounceEnabled', True)
    assert len(run_loop(monkeypatch, [keep, keep])) == 1


def test_open_beta_channel_is_the_owners_and_off_by_default():
    from pathlib import Path
    assert closed_beta.OPEN_BETA_CHANNEL_ID == 1490433188680700105 != closed_beta.AUTHORIZED_CHANNEL_ID
    example = json.loads((Path(__file__).parents[1]/'Config.example.json').read_text(encoding='utf-8'))
    assert (example['OpenBetaAnnounceEnabled'], example['OpenBetaGuildID'], example['OpenBetaChannelIDs']) == (False, 0, [])
