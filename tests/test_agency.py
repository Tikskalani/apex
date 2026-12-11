"""Agency-grade controls: the audit record of what was sent, review before submit, the quality bar,
the activity log and the client report."""
import json
import sys

import pytest


@pytest.fixture
def db(server, tmp_path, monkeypatch):
    monkeypatch.setenv('APEX_DB', str(tmp_path / 'a.db'))
    server.store.init()
    return server.store


def _ready_item(st, pid, company, fit, score_before=60, score_after=70, attempt=None, title='AI Engineer'):
    st.add_queue_items(pid, [{'title': title, 'company': company, 'url': f'https://jobs.ashbyhq.com/{company.lower()}/{1 if title == "AI Engineer" else len(title)}',
                              'posting': 'p' * 700, 'fit': fit, 'reasons': {}}])
    i = next(x for x in st.list_queue(pid) if x['company'] == company and x['title'] == title)
    kit = {'resume': 'r', 'cover_letter': 'c', 'struct': {'name': 'Jo Rivera'}, 'score_before': score_before, 'score_after': score_after}
    if attempt:
        kit['attempt'] = attempt
    st.update_queue_item(i['id'], status='ready', kit=kit)
    return i['id']


def test_quality_bar_and_review_mode_in_the_autopilot(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True, 'auto_prepare': 5,
                           'min_fit_submit': 60, 'review_first': True})['id']
    good = _ready_item(st, pid, 'Good', 80)
    _ready_item(st, pid, 'Low', 45)
    vetoed = _ready_item(st, pid, 'Vetoed', 85, score_before=70, score_after=50)
    calls = []
    monkeypatch.setattr(server, 'agent_submit', lambda qid, owner='', **kw: calls.append((qid, kw)) or {'status': 'filled'})
    server.agent_autosubmit()
    # A tailored resume the judge scored lower was already replaced by the original (the veto),
    # so that kit goes too: 28 of 83 real applications were once held back for this non-reason.
    assert sorted(c[0] for c in calls) == sorted([good, vetoed]) and all(c[1] == {'do_submit': False} for c in calls), \
        'the jobs above the bar, and only filled (review mode)'
    att = {i['company']: ((i['kit'] or {}).get('attempt') or {}) for i in st.list_queue(pid)}
    assert att['Low']['status'] == 'below_bar' and 'under your bar of 60' in att['Low']['detail']
    assert server.below_bar({'fit': 90, 'kit': {'score_before': 70, 'score_after': 50}}, 55) == ''


def test_everything_prepared_goes_not_only_the_daily_number(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True, 'auto_prepare': 1})['id']
    ids = [_ready_item(st, pid, f'Co{n}', 80) for n in range(4)]
    calls = []
    monkeypatch.setattr(server, 'agent_submit', lambda qid, owner='', **kw: calls.append(qid) or {'status': 'submitted'})
    server.agent_autosubmit()
    assert sorted(calls) == sorted(ids), 'approved jobs are not rationed to the auto-prepare number'
    monkeypatch.setattr(server, 'AGENT_HOLD', True)
    calls.clear()
    server.agent_autosubmit()
    assert calls == [], 'APEX_AGENT_HOLD: nothing is submitted by itself'


def test_stalled_applications_go_again_when_their_cause_is_gone(server, db):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    q = 'How many years of experience do you have as a software engineer? *'
    asked = _ready_item(st, pid, 'Asked', 80, attempt={'status': 'needs_you', 'missing': [q], 'detail': '',
                                                        'questions': {q: {'kind': 'select', 'options': ['0-2', '3-5', '6+']}}})
    held = _ready_item(st, pid, 'Held', 80, attempt={'status': 'below_bar', 'detail': 'the tailored resume scored 60, below the original 61', 'missing': []})
    gh = _ready_item(st, pid, 'Embed', 80, attempt={'status': 'needs_you', 'missing': ['APEX could not find the application form on job-boards.greenhouse.io; open it'],
                                                    'detail': 'APEX could not find the application form on job-boards.greenhouse.io; open it'})
    code = _ready_item(st, pid, 'Code', 80, attempt={'status': 'unconfirmed', 'detail': 'no confirmation appeared after Submit', 'missing': [],
                                                     'url_final': 'https://job-boards.greenhouse.io/x/jobs/1'})
    other = _ready_item(st, pid, 'Other', 80, attempt={'status': 'unconfirmed', 'detail': 'no confirmation appeared after Submit', 'missing': [],
                                                       'url_final': 'https://careers.example.com/apply/1'})
    copy = _ready_item(st, pid, 'Copy', 80, attempt={'status': 'needs_you', 'missing': ['jobleads.com only has a copy of this posting and no link'],
                                                     'detail': 'jobleads.com only has a copy of this posting and no link'})
    has = lambda: {i['company'] for i in st.list_queue(pid) if (i['kit'] or {}).get('attempt')}
    qs = server.agent_questions(pid)['questions']
    assert [(r['question'], r['options'], r['jobs'], r['answer']) for r in qs] == [(q, ['0-2', '3-5', '6+'], ['Asked: AI Engineer'], '')], \
        'only real questions are asked, each with its choices'
    assert server.requeue_stalled(pid) == 2 and has() == {'Asked', 'Other', 'Copy', 'Code'}, \
        'once per release: the score hold and the Greenhouse form; never a maybe-submitted form, here or elsewhere'
    for i in (held, gh, code):
        st.update_queue_item(i, kit=dict(st.get_queue_item(i)['kit'], attempt={'status': 'error', 'detail': 'again', 'missing': []}))
    st.update_queue_item(code, kit=dict(st.get_queue_item(code)['kit'], attempt={'status': 'unconfirmed', 'detail': 'x', 'missing': [],
                                                                               'url_final': 'https://job-boards.greenhouse.io/x/jobs/1'}))
    assert server.requeue_stalled(pid) == 0, 'not again by itself within the same release'
    r = server.agent_answer(pid, {q: '6+'})
    assert r == {'saved': 1, 'retrying': 1} and 'Asked' not in has()
    assert st.get_profile(pid)['answers']['custom'] == {'how many years of experience do you have as a software engineer': '6+'}
    # the profile editor saves answers without `custom`: the person's answers survive
    st.save_profile({'id': pid, 'name': 'Me', 'targets': 'AI Engineer', 'answers': {'authorized': 'Yes'}})
    assert st.get_profile(pid)['answers'] == {'authorized': 'Yes', 'custom': {'how many years of experience do you have as a software engineer': '6+'}}
    assert server.agent_questions(pid)['questions'] == []
    assert asked and copy and other


def test_links_and_files_that_went_out_wrong(server):
    assert server.profile_link('linkedin', 'https://www.linkedin.com/') == '', 'a bare linkedin.com is nobody\'s profile'
    assert server.profile_link('linkedin', 'linkedin.com/in/jo-rivera') == 'linkedin.com/in/jo-rivera'
    assert server.profile_link('github', 'github.com/jorivera') == 'github.com/jorivera' and server.profile_link('github', 'https://github.com/') == ''
    assert server.profile_link('site', 'https://jorivera.dev') == 'https://jorivera.dev' and server.profile_link('site', 'Portfolio') == ''
    item = {'id': 'abcdef123456', 'company': 'Samsara', 'kit': {'struct': {'name': 'Jo Rivera', 'linkedin': 'https://www.linkedin.com/',
                                                                           'website': 'github.com/jorivera'}}, 'reasons': {}}
    c = server._contact(item, {'location': 'Houston, TX'})
    assert (c['linkedin'], c['github'], c['website'], c['employer']) == ('', 'github.com/jorivera', '', 'Samsara')
    a, b = server.file_stem(item, {'name': 'Jo Rivera'}), server.file_stem(dict(item, id='ffffff999999'), {'name': 'Jo Rivera'})
    assert a == 'Jo_Rivera_Samsara_abcdef' and a != b, 'two jobs at one company keep separate files'


def test_the_security_code_is_read_from_the_inbox_only_for_that_company(server):
    mails = [{'subject': 'Security code for your application to Cresta', 'body': 'Copy and paste this code into the security code field on your application: 6IXG9sum After you enter'},
             {'subject': 'Security code for your application to May Mobility', 'body': 'Copy and paste this code into the security code field on your application: nIFLfjy3 After you enter the code'},
             {'subject': 'Your weekly digest', 'body': 'code: ABCDEFGH'}]
    assert server.inbox_code('May Mobility', wait=0, fetch=lambda: mails) == 'nIFLfjy3'
    assert server.inbox_code('Cresta', wait=0, fetch=lambda: mails) == '6IXG9sum'
    assert server.inbox_code('Reddit', wait=0, fetch=lambda: mails) is None, 'another company\'s code is never used'


def test_a_job_board_copy_with_no_employer_route_costs_nothing(server, monkeypatch):
    monkeypatch.setattr(server, 'FIXTURE_JOBS', '')
    monkeypatch.setattr(server, 'find_direct_posting', lambda company, title: None)
    copy = {'url': 'https://www.jobleads.com/us/job/x', 'company': 'Infosys', 'title': 'Senior AI Engineer', 'reasons': {}}
    with pytest.raises(RuntimeError, match='only has a copy of this posting'):
        server.apply_route(copy)
    assert server.apply_route(dict(copy, reasons={'website': 'https://infosys.com'})) == '', 'the employer site is searched at apply time'
    monkeypatch.setattr(server, 'find_direct_posting', lambda company, title: {'url': 'https://job-boards.greenhouse.io/infosys/jobs/9'})
    assert server.apply_route(copy) == 'https://job-boards.greenhouse.io/infosys/jobs/9'
    assert server.apply_route({'url': 'https://jobs.ashbyhq.com/acme/1', 'company': 'Acme', 'title': 'AI Engineer'}) == ''
    assert server.apply_route({'url': 'https://careers.acme.com/jobs/1', 'company': 'Acme', 'title': 'AI Engineer'}) == '', "an employer's own site"


def test_submit_now_falls_back_to_a_full_apply_when_nothing_is_filled(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200})['id']
    qid = _ready_item(st, pid, 'Acme', 80)
    monkeypatch.setattr(server, 'agent_submit', lambda q, owner='', **kw: {'status': 'submitted', 'via': 'full', **kw})
    assert server.agent_submit_now(qid)['via'] == 'full'
    qid2 = _ready_item(st, pid, 'Beta', 80, attempt={'status': 'filled', 'url_final': 'https://jobs.ashbyhq.com/beta/1/application', 'record': {'Email': 'jo@x'}})
    monkeypatch.setattr(server.apex_apply, 'submit_open', lambda url, shot: ({'status': 'submitted', 'detail': 'Thank you for applying!', 'url': url, 'missing': []}, ''))
    monkeypatch.setattr(server, 'agent_mark_applied', lambda q, owner='': st.create_application({'company': 'Beta', 'role': 'AI Engineer', 'status': 'applied'})[0])
    r = server.agent_submit_now(qid2)
    assert r['status'] == 'submitted' and r['application_id']
    app = st.get_application(r['application_id'], with_history=True)
    rec = next(x for x in app['artifacts'] if x['kind'] == 'submission_record')
    assert json.loads(rec['content'])['answers'] == {'Email': 'jo@x'}
    assert ((st.get_queue_item(qid2)['kit'] or {}).get('submission') or {}).get('record') == {'Email': 'jo@x'}
    with pytest.raises(st.StoreError):
        server.agent_submit_now('nope')


def test_activity_log_and_client_report(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Dana', 'targets': 'AI Engineer', 'base_resume': 'x' * 200})['id']
    monkeypatch.setattr(server, '_local_today', lambda: '2026-10-25')
    a, _ = st.create_application({'company': 'Acme', 'role': 'AI Engineer', 'status': 'applied', 'applied_on': '2026-10-22'})
    st.update_application(a['id'], {'status': 'interview'})
    st.record_followup_sent(a['id'], by='apex', to='rec@acme.com')
    _ready_item(st, pid, 'Held', 40, attempt={'status': 'below_bar', 'detail': 'fit 40 is under your bar of 55', 'at': '2026-10-25 08:00'})
    sub_ = _ready_item(st, pid, 'Sent', 80)
    kit = dict(st.get_queue_item(sub_)['kit'], submission={'status': 'submitted', 'at': '2026-10-25 07:30', 'detail': 'Thanks for applying', 'record': {}})
    st.update_queue_item(sub_, status='applied', kit=kit, application_id=a['id'])
    act = server.agent_activity(pid=pid)
    kinds = [x['kind'] for x in act]
    assert 'submitted' in kinds and 'below_bar' in kinds and 'followup_sent' in kinds and 'status' in kinds
    assert act == sorted(act, key=lambda x: x['at'], reverse=True)
    d = server.client_report_data(pid=pid)
    assert d['client'] == 'Me' and d['profile'] == 'Dana' and d['submitted'][0]['company'] == 'Acme' and d['submitted'][0]['how'] == 'APEX'
    assert d['replies'][0]['to'] == 'interview' and d['followups'][0]['by'] == 'apex' and d['needs'][0]['company'] == 'Held'
    html = server.client_report_html(pid=pid)
    assert 'job search report' in html and 'Acme' in html and 'Held' in html and 'Waiting on the client' in html
    with pytest.raises(st.StoreError):
        server.client_report_data(pid='nope')


# â”€â”€ running unattended: keys from the page, secrets at rest, status, dead jobs, freshness â”€â”€

def test_passwords_are_encrypted_at_rest_and_read_back(server, db):
    import sqlite3
    import sys
    st = db
    secret = 'Tr0ub4dor-and-3'
    assert st.unprotect(st.protect(secret)) == secret and st.unprotect('plain text from before') == 'plain text from before'
    assert st.protect('') == '' and st.unprotect('dpapi:not-base64!') == ''
    st.save_login('acme.wd5.myworkdayjobs.com', 'jo@example.com', secret)
    assert st.logins()['acme.wd5.myworkdayjobs.com'] == {'email': 'jo@example.com', 'password': secret}
    assert st.reveal_login('acme.wd5.myworkdayjobs.com')['password'] == secret
    raw = sqlite3.connect(st.db_path()).execute('select password from logins').fetchone()[0]
    if sys.platform == 'win32':
        assert raw.startswith('dpapi:') and secret not in raw, 'the database does not hold the password in the clear'


def test_keys_typed_into_the_page_are_checked_saved_encrypted_and_applied(server, monkeypatch):
    import json
    import os
    monkeypatch.setattr(server, 'ANTHROPIC_BASE', 'http://127.0.0.1:9')      # no call to Anthropic from a test
    for bad, why in (({}, 'Paste a key first'), ({'anthropic': 'short'}, 'does not look like'),
                     ({'anthropic': 'sk-proj-' + 'a' * 40}, 'starts with sk-ant-'), ({'jsearch': 'has spaces in it' + '!' * 20}, 'does not look like')):
        with pytest.raises(server.store.StoreError, match=why):
            server.save_keys(bad)
    assert not os.path.exists(server.CONFIG_PATH), 'a rejected key writes nothing'
    try:
        with open(server.CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump({'Anthropic_API_KEy': 'sk-ant-old' + 'x' * 30, 'SMTP_HOST': 'smtp.gmail.com'}, f)
        key = 'sk-ant-api03-' + 'k' * 60
        r = server.save_keys({'anthropic': '  ' + key + '\n'})
        assert r == {'saved': ['anthropic'], 'ai_ready': True, 'jsearch': False, 'model': 'claude-opus-5-5'}
        cfg = json.load(open(server.CONFIG_PATH, encoding='utf-8'))
        assert set(cfg) == {'ANTHROPIC_KEY', 'SMTP_HOST'}, 'the other spelling of the key name is replaced, the rest kept'
        assert server.store.unprotect(cfg['ANTHROPIC_KEY']) == key and key not in json.dumps(r)
        if sys.platform == 'win32':
            assert key not in open(server.CONFIG_PATH, encoding='utf-8').read()
        assert server.ANTHROPIC_KEY == key and server.AI_PROBLEM == '' and server.MODEL_CHECK == 'claude-haiku-5-5', 'applied without a restart'
    finally:
        if os.path.exists(server.CONFIG_PATH):
            os.remove(server.CONFIG_PATH)
        server.apply_keys()
    assert server.AI_PROBLEM and 'Paste your Anthropic key' in server.AI_PROBLEM


def test_starting_with_windows_is_the_users_own_run_entry(server, monkeypatch):
    cmd = server.autostart_command()
    assert 'launch_apex.pyw" --no-browser --quiet' in cmd and 'pythonw.exe' in cmd
    monkeypatch.setattr(server, 'HOSTED', True)
    assert server.autostart(True) == {'supported': False, 'enabled': False}, 'never on a hosted server'
    monkeypatch.setattr(server, 'HOSTED', False)
    if sys.platform != 'win32':
        assert server.autostart() == {'supported': False, 'enabled': False}
        return
    monkeypatch.setattr(server, 'AUTOSTART_NAME', 'APEX-pytest')
    try:
        assert server.autostart(True) == {'supported': True, 'enabled': True}
    finally:
        assert server.autostart(False) == {'supported': True, 'enabled': False}


def test_status_counts_what_waits_and_dead_jobs_leave_the_queue(server, db):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    q = 'What is the zip code of your primary residence?*'
    _ready_item(st, pid, 'Q1', 80, attempt={'status': 'needs_you', 'missing': [q], 'detail': ''})
    _ready_item(st, pid, 'Q2', 80, attempt={'status': 'invalid', 'missing': [q, 'AI Policy for Interviewers*'], 'detail': 'x'})
    _ready_item(st, pid, 'Code', 80, attempt={'status': 'code', 'missing': [], 'detail': 'emailed'})
    _ready_item(st, pid, 'Bot', 80, attempt={'status': 'captcha', 'missing': [], 'detail': ''})
    copy = _ready_item(st, pid, 'Copy', 80, attempt={'status': 'needs_you', 'missing': ['jobleads.com only has a copy of this posting and no link'],
                                                     'detail': 'jobleads.com only has a copy of this posting and no link'})
    s = server.agent_status(pid)
    assert s['waiting'] == {'questions': 2, 'codes': 1, 'bot_checks': 1, 'review': 0, 'other': 1} and s['waiting_total'] == 5
    assert s['auto_submit'] is True and s['sent'] == 0 and s['mailbox'] is False and s['started'] and s['replies'] == 0 and s['spent_usd'] == 0 and s['once_usd'] == 0
    assert server.retire_unsendable(pid) == 1 and server.retire_unsendable(pid) == 0
    gone = st.get_queue_item(copy)
    assert gone['status'] == 'skipped' and gone['kit']['attempt']['status'] == 'no_route'
    assert server.agent_status(pid)['waiting']['other'] == 0


def test_fresh_postings_rank_higher_and_old_ones_lower(server):
    from datetime import date, timedelta
    today = date(2026, 12, 3)
    ago = lambda n: (today - timedelta(days=n)).isoformat()
    f = lambda n: server.freshness(ago(n), today.isoformat())
    assert (f(0), f(2), f(5), f(14), f(30)) == (6, 6, 3, 0, -6) and server.freshness('', today.isoformat()) == 0


# â”€â”€ the lean tier: one-time parts, then no model call per job â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
LEAN_RESUME = """Jo Rivera
jo@example.com | 555-0100

SKILLS
Languages: Python, SQL, TypeScript

EXPERIENCE
Engineer, Acme (2020 - 2024)
- Built weekly revenue reporting in SQL for the finance team
"""


def test_a_lean_kit_makes_no_model_call(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'tier': 'lean', 'auto_prepare': 150, 'daily_limit': 200})['id']
    prof = st.get_profile(pid)
    assert (prof['tier'], prof['auto_prepare'], prof['daily_limit']) == ('lean', 150, 200)
    struct = {'name': 'Jo Rivera', 'email': 'jo@example.com', 'skills': {'groups': [{'label': 'Languages', 'items': ['Python', 'SQL', 'TypeScript']}],
                                                                        'technical': ['Python', 'TypeScript']}}
    built = []
    monkeypatch.setattr(server, 'lean_parts', lambda prof, owner='', log=None: built.append(1) or (LEAN_RESUME, struct, 'I build reporting in SQL.'))
    monkeypatch.setattr(server, 'gpt', lambda *a, **k: (_ for _ in ()).throw(AssertionError('a lean kit must not call a model')))
    st.add_queue_items(pid, [{'title': 'AI Engineer', 'company': 'Acme', 'url': 'https://jobs.ashbyhq.com/acme/1', 'fit': 80,
                              'posting': 'We want TypeScript first, then SQL. Kubernetes too. ' * 12, 'reasons': {'missing': ['Kubernetes']}}])
    item = st.get_queue_item(st.list_queue(pid)[0]['id'])
    kit = server.agent_prepare(item)
    assert (kit['tier'], kit['cost_usd'], kit['calls']) == ('lean', 0.0, 0) and built == [1]
    assert 'Languages: SQL, TypeScript, Python' in kit['resume'] and 'Kubernetes' not in kit['resume']
    assert kit['struct']['skills']['groups'][0]['items'] == ['SQL', 'TypeScript', 'Python'] and kit['struct']['skills']['technical'] == ['TypeScript', 'Python']
    assert struct['skills']['groups'][0]['items'] == ['Python', 'SQL', 'TypeScript'], 'the stored parts are not changed in place'
    assert kit['cover_letter'] == 'Re: AI Engineer, Acme\n\nI build reporting in SQL.' and kit['gaps'] == ['Kubernetes'] and kit['changes'] == 1
    assert server.cost_per_job(prof) == {'usd': 0.005, 'measured': 0, 'tier': 'lean'}


def test_lean_routes_everything_to_the_check_model(server, monkeypatch):
    calls = []
    monkeypatch.setattr(server, '_claude', lambda model, *a, **k: calls.append(model) or '{}')
    monkeypatch.setattr(server, 'MODEL_CHECK', 'claude-haiku-5-5')
    token = server._TIER.set('lean')
    try:
        server.gpt('You answer.', 'x')
        server.engine_llm(server.engine.VERIFY_SYSTEM, 'x')
        server.engine_llm(server.engine.REPAIR_SYSTEM, 'x')
    finally:
        server._TIER.reset(token)
    assert calls == ['claude-haiku-5-5'] * 3


def test_a_generic_answer_is_written_once_and_reused(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'tier': 'lean'})['id']
    item = {'title': 'AI Engineer', 'company': 'Acme', 'posting': 'p', 'kit': {'resume': LEAN_RESUME}}
    asked = []
    monkeypatch.setattr(server, 'gpt', lambda system, user, **k: asked.append(user[-60:]) or 'I built weekly revenue reporting in SQL.')
    monkeypatch.setattr(server, 'fact_checked', lambda items, *a, **k: ({'a': items['a']['text']}, {}))
    ask = server.application_answerer(item, st.get_profile(pid))
    assert ask('Describe a project you are proud of.', []) == 'I built weekly revenue reporting in SQL.' and len(asked) == 1
    assert ask('Describe a project you are proud of', []) == 'I built weekly revenue reporting in SQL.' and len(asked) == 1, 'same question: no second call'
    again = server.application_answerer(dict(item, company='Globex'), st.get_profile(pid))
    assert again('Describe a project you are proud of.', []) and len(asked) == 1, 'another application reuses it'
    assert ask('Why do you want to work at Acme?', []) and len(asked) == 2
    assert ask('Why do you want to work at Acme?', []) and len(asked) == 3, 'a question about this company is never reused'
    bank = st.get_profile(pid)['answers']['bank']
    assert list(bank) == ['describe a project you are proud of']
    st.save_profile({'id': pid, 'name': 'Me', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'answers': {'authorized': 'Yes'}})
    assert st.get_profile(pid)['answers']['bank'] == bank, 'saving the profile keeps the bank'


def test_lean_parts_are_built_once_even_when_the_parse_fails_and_per_profile(server, db, monkeypatch):
    st = db
    a = st.save_profile({'name': 'A', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'tier': 'lean'})
    b = st.save_profile({'name': 'B', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME + '- More\n', 'tier': 'lean'})
    calls = {'parse': 0, 'letter': 0}
    monkeypatch.setattr(server, 'profile_base', lambda prof, owner='', log=None: prof['base_resume'])
    monkeypatch.setattr(server, 'parse_resume_struct', lambda text, model=None: calls.__setitem__('parse', calls['parse'] + 1) or (_ for _ in ()).throw(ValueError('bad json')))
    monkeypatch.setattr(server, 'cover_letter', lambda *x, **k: calls.__setitem__('letter', calls['letter'] + 1) or {'letter': 'L', 'withheld': []})
    for _ in range(3):
        base, struct, letter = server.lean_parts(a)
        assert struct is None and letter == 'L'
    assert calls == {'parse': 1, 'letter': 1}, 'a failed parse is not paid for again by every job'
    assert server._base_lock('', a['id']) is server._base_lock('', a['id']) and server._base_lock('', a['id']) is not server._base_lock('', b['id'])
    with server._base_lock('', a['id']):                 # one profile building does not block another
        assert server._base_lock('', b['id']).acquire(timeout=1)
        server._base_lock('', b['id']).release()


# â”€â”€ fit by role, replies from the mailbox â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_roles_outside_the_targets_lose_fit(server):
    targets = ['AI Engineer', 'Forward Deployed Engineer', 'ML Engineer']
    assert server.role_penalty('Senior Applied AI Engineer, Enterprise AI', targets) == 0
    assert server.role_penalty('Lead Machine Learning Engineer - Localization', targets) == 0, 'ML Engineer is one of the targets'
    assert server.role_penalty('Staff Data Scientist - Credit and Lending', targets) == 15
    assert server.role_penalty('Sr. Counsel - Product, Engineering & AI', targets) == 40
    assert server.role_penalty('Account Executive, AI', targets) == 40
    assert server.role_penalty('Account Executive, AI', ['Account Executive']) == 0, 'unless that is what the profile wants'


def test_replies_are_read_by_their_own_words(server):
    c = server.classify_reply
    assert c('Update on your application', 'Unfortunately we have decided to move forward with other candidates.') == 'rejected'
    assert c('Thank you for applying to Cresta', 'We received your application and will be in touch about an interview if there is a fit.') == 'received'
    assert c('Next steps with Acme', 'We would love to chat. Could you share your availability for a phone screen?') == 'interview'
    assert c('Security code for your application to Cresta', 'code: 12345678') == ''
    assert c('10 new jobs for you', 'interview tips inside') == '' and c('Lunch?', 'see you at noon') == ''


def test_reading_replies_updates_the_tracker_once(server, db):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    acme = st.create_application({'company': 'Acme Robotics', 'role': 'AI Engineer', 'status': 'applied'})[0]
    globex = st.create_application({'company': 'Globex', 'role': 'AI Engineer', 'status': 'applied'})[0]
    qid = _ready_item(st, pid, 'Initech', 80, attempt={'status': 'unconfirmed', 'detail': 'no confirmation appeared after Submit', 'missing': []})
    mails = [
        {'from': 'Acme Robotics Recruiting <no-reply@greenhouse.io>', 'subject': 'Your application to Acme Robotics', 'date': 'Tue, 8 Dec',
         'body': 'Unfortunately we will not be moving forward with your application.'},
        {'from': 'Dana <dana@globex.com>', 'subject': 'Globex: next steps', 'date': 'Tue, 8 Dec', 'body': 'Could you share your availability for an interview next week?'},
        {'from': 'Initech Careers <jobs@initech.com>', 'subject': 'Thank you for applying to Initech', 'date': 'Tue, 8 Dec', 'body': 'We received your application.'},
        {'from': 'Hooli <jobs@hooli.com>', 'subject': 'Thank you for applying to Hooli', 'date': 'Tue, 8 Dec', 'body': 'We received your application.'},
        {'from': 'news@jobboard.com', 'subject': '10 new jobs for you', 'date': 'Tue, 8 Dec', 'body': 'Acme Robotics is hiring. Interview tips inside.'},
    ]
    r = server.read_replies(fetch=lambda: mails)
    assert r == {'read': 3, 'rejected': 1, 'interview': 1, 'confirmed': 1, 'verified': 0, 'mailbox': True}
    a = st.get_application(acme['id'])
    assert a['status'] == 'rejected' and a['last_reply_on'] == st._today() and 'Rejection by email' in a['notes']
    g = st.get_application(globex['id'])
    assert g['status'] == 'applied' and g['last_reply_on'] == st._today() and 'Interview request by email' in g['notes'], 'noted, the person moves it'
    assert st.get_queue_item(qid)['status'] == 'applied', 'the confirmation email filed the unconfirmed form as applied'
    filed = next(a for a in st.list_applications() if a['company'] == 'Initech')
    assert 'Confirmation by email' in filed['notes'] and not filed['last_reply_on'], 'a confirmation is proof, not a reply'
    assert server.read_replies(fetch=lambda: mails)['read'] == 0, 'each message is handled once'
    assert server.read_replies() == {'read': 0, 'rejected': 0, 'interview': 0, 'confirmed': 0, 'verified': 0, 'mailbox': False}, 'no mailbox: nothing is read'


def test_a_form_at_the_code_step_is_never_sent_twice_blind(server, db, monkeypatch):
    """2026-12-08: employers confirmed seven applications APEX had left at "waiting on a code", and a retry sent one twice."""
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    code = {'status': 'code', 'detail': 'the site emailed you a security code', 'missing': [], 'url_final': 'https://job-boards.greenhouse.io/acme/jobs/1'}
    lead = _ready_item(st, pid, 'Acme', 80, attempt=dict(code), title='Lead Forward Deployed Engineer (AI Enablement)')
    plat = _ready_item(st, pid, 'Acme', 80, attempt=dict(code), title='Senior Software Engineer, AI & Science Platform')
    old = st.create_application({'company': 'Acme', 'role': 'Senior Forward Deployed Engineer', 'status': 'applied'})[0]
    waiting = lambda: {i['title'][:4] for i in st.list_queue(pid, statuses=('ready',)) if (i['kit'] or {}).get('attempt')}
    assert server.requeue_stalled(pid) == 0 and waiting() == {'Lead', 'Seni'}, 'no mailbox: APEX cannot know, so it does not send again'
    mails = [{'from': 'no-reply@us.greenhouse-mail.io', 'subject': 'Thank you for your interest in joining Acme', 'date': 'd1',
              'body': 'Hi Jo, We have received your application for our Senior Software Engineer, AI &amp; Science Platform role and are reviewing it.'}]
    monkeypatch.setattr(server, 'smtp_ready', lambda: True)
    monkeypatch.setattr(server, 'read_replies', lambda owner='', fetch=None, _r=server.read_replies: _r(owner, fetch=lambda: mails))
    assert server.requeue_stalled(pid) == 0, 'mailbox read, but the form is minutes old: its confirmation may still be on the way'
    assert st.get_queue_item(plat)['status'] == 'applied', 'the confirmation names the role: that job is filed, though another Acme job is tracked'
    assert st.get_queue_item(lead)['status'] == 'ready' and st.get_application(old['id'])['status'] == 'applied'
    monkeypatch.setattr(server, '_minutes_since', lambda iso: 45)
    assert server.requeue_stalled(pid) == 1 and waiting() == set(), 'half an hour on with no confirmation in the mailbox: once more'


def test_the_referral_note_is_checked_once_and_headed_per_job(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'tier': 'lean'})['id']
    drafts = iter(['I led a team of 40 engineers at Google.', 'I built weekly revenue reporting in SQL. Would you spare 15 minutes?'])
    wrote = []
    monkeypatch.setattr(server, 'gpt', lambda system, user, **k: wrote.append(user) or next(drafts))
    monkeypatch.setattr(server, 'fact_checked', lambda items, *a, **k: ({}, {'note': ['no team of 40 in the resume']}) if 'Google' in items['note']['text']
                        else ({'note': items['note']['text']}, {}))
    note = server.referral_note(LEAN_RESUME)
    assert note.startswith('I built weekly revenue reporting') and len(wrote) == 2 and 'no team of 40' in wrote[1], 'the rejected claim is named to the second draft'
    monkeypatch.setattr(server, 'gpt', lambda *a, **k: 'Hi [name], I built things.')
    monkeypatch.setattr(server, 'fact_checked', lambda items, *a, **k: ({'note': items['note']['text']}, {}))
    assert server.referral_note(LEAN_RESUME) == '', 'a placeholder left in the note: not sendable'
    item = {'title': 'AI Engineer', 'company': 'Acme', 'profile_id': pid, 'status': 'ready', 'kit': {'resume': 'r'}}
    assert server.outreach_for(item, note) == 'Hi [name],\n\nI just applied for the AI Engineer role at Acme. ' + note
    assert server.outreach_for(item, '') == '' and server.with_outreach(item)['kit'].get('outreach') is None, 'no note: no message'
    st.set_profile_parts(pid, {'key': 'k', 'struct': {'name': 'Jo'}, 'letter': 'L', 'note': note})
    assert server.with_outreach(item)['kit']['outreach'].endswith(note), 'a kit made before the note existed gets it when shown'
    assert 'outreach' not in item['kit'], 'and is not changed in place'
    assert server.with_outreach(dict(item, status='proposed'))['kit'].get('outreach') is None


def test_parts_made_before_the_note_get_it_once(server, db, monkeypatch):
    st = db
    p = st.save_profile({'name': 'A', 'targets': 'AI Engineer', 'base_resume': LEAN_RESUME, 'tier': 'lean'})
    calls = {'note': 0, 'letter': 0}
    monkeypatch.setattr(server, 'profile_base', lambda prof, owner='', log=None: prof['base_resume'])
    monkeypatch.setattr(server, 'parse_resume_struct', lambda text, model=None: {'name': 'Jo Rivera'})
    monkeypatch.setattr(server, 'verify_struct', lambda s, text: (s, []))
    monkeypatch.setattr(server, 'cover_letter', lambda *x, **k: calls.__setitem__('letter', calls['letter'] + 1) or {'letter': 'L', 'withheld': []})
    monkeypatch.setattr(server, 'referral_note', lambda base: calls.__setitem__('note', calls['note'] + 1) or 'N')
    server.lean_parts(p)
    parts = st.get_profile(p['id'])['base_parts']
    assert parts['note'] == 'N' and calls == {'note': 1, 'letter': 1}
    st.set_profile_parts(p['id'], {k: v for k, v in parts.items() if k != 'note'})      # as parts made by an earlier release
    for _ in range(3):
        server.lean_parts(p)
    assert st.get_profile(p['id'])['base_parts']['note'] == 'N' and calls == {'note': 2, 'letter': 1}, 'one call, once; the letter is not rewritten'


def test_a_workday_link_is_read_from_its_public_posting(server, monkeypatch):
    asked = []
    body = {'jobPostingInfo': {'title': 'Senior AI Engineer', 'location': 'US, CA, Santa Clara', 'externalUrl': 'https://acme.wd5.myworkdayjobs.com/Careers/job/x/Senior-AI-Engineer_JR1',
                               'jobDescription': '<p>Build <b>agents</b> with Python &amp; SQL.</p>'}, 'hiringOrganization': {'name': '2100 Acme Corporation'}}
    monkeypatch.setattr(server, 'http_get', lambda url, **k: asked.append(url) or server.json.dumps(body))
    monkeypatch.setattr(server, 'gpt', lambda *a, **k: (_ for _ in ()).throw(AssertionError('no model is needed to read a Workday posting')))
    j = server.fetch_posting('https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/US-CA-Santa-Clara/Senior-AI-Engineer_JR1?source=x')
    assert asked == ['https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/US-CA-Santa-Clara/Senior-AI-Engineer_JR1']
    assert (j['title'], j['company'], j['location'], j['source']) == ('Senior AI Engineer', 'Acme Corporation', 'US, CA, Santa Clara', 'Workday')
    assert 'agents' in j['posting'] and 'Python & SQL' in j['posting'] and '<' not in j['posting']
    monkeypatch.setattr(server, 'http_get', lambda url, **k: '{}')
    with pytest.raises(server.store.StoreError, match='no longer lists'):
        server.fetch_posting('https://acme.wd5.myworkdayjobs.com/Careers/job/x/Gone_JR2')


def test_workday_sites_are_searched_and_read(server, monkeypatch):
    from datetime import date
    calls = []

    def fake(url, headers=None, timeout=0, max_bytes=0, data=None):
        calls.append((url, data))
        if url.endswith('/jobs'):
            if 'acme' not in url:
                return None                               # a site that refuses: nothing from it, no error
            return server.json.dumps({'jobPostings': [
                {'title': 'Senior AI Engineer', 'externalPath': '/job/US-TX-Houston/Senior-AI-Engineer_R1', 'postedOn': 'Posted 3 Days Ago'},
                {'title': 'Payroll Specialist', 'externalPath': '/job/x/Payroll_R2', 'postedOn': 'Posted Today'}]})
        return server.json.dumps({'jobPostingInfo': {'title': 'Senior AI Engineer', 'location': 'US, TX, Houston',
                                                     'additionalLocations': ['US, CA, Santa Clara'], 'startDate': '2026-12-08',
                                                     'jobDescription': '<p>Build agents &amp; evals.</p>',
                                                     'externalUrl': 'https://acme.wd5.myworkdayjobs.com/Careers/job/US-TX-Houston/Senior-AI-Engineer_R1'}})
    monkeypatch.setattr(server, 'http_get', fake)
    monkeypatch.setattr(server, 'WORKDAY_SITES', [('acme', 'wd5', 'Careers', 'Acme'), ('other', 'wd1', 'Ext', 'Other')])
    monkeypatch.setattr(server, 'WORKDAY_PAUSE', 0)
    monkeypatch.setattr(server.time, 'sleep', lambda s: None)
    monkeypatch.setattr(server, '_WD_CACHE', {})
    monkeypatch.setattr(server, 'FIXTURE_JOBS', '')
    jobs = server.workday_board_jobs('AI Engineer')
    assert [(j['title'], j['company'], j['source']) for j in jobs] == [('Senior AI Engineer', 'Acme', 'Workday')]
    j = jobs[0]
    assert j['location'] == 'US, TX, Houston; US, CA, Santa Clara' and j['posted'] == '2026-12-08' and j['text'] == 'Build agents & evals.'
    assert j['url'].startswith('https://acme.wd5.myworkdayjobs.com/Careers/job/')
    assert calls[0][1]['searchText'] == 'AI Engineer', 'the search is a POST with the query'
    assert not any('Payroll' in u for u, _ in calls), 'a title that does not match is never read'
    n = len(calls)
    assert server.workday_board_jobs('AI Engineer') == jobs and len(calls) == n, 'cached'
    started = []
    monkeypatch.setattr(server.threading, 'Thread', lambda target, daemon: type('T', (), {'start': lambda self: started.append(1)})())
    assert server.workday_board_jobs('ML Engineer', wait=False) == [] and started == [1], 'a search never waits: the pass runs behind it'
    assert server.workday_board_jobs('ML Engineer', wait=False) == [] and started == [1], 'and is started once'
    assert server._wd_posted('Posted Yesterday', date(2026, 12, 11)) == '2026-12-10'
    assert server._wd_posted('Posted 30+ Days Ago', date(2026, 12, 11)) == ''
    assert server.foreign_remote('PRC, Shanghai') and server.foreign_remote('Costa Rica, San Jose') and not server.foreign_remote('US, CA, San Jose')


def test_a_new_workday_account_is_verified_from_the_mailbox(server, db, monkeypatch):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    wait = {'status': 'needs_you', 'missing': ['x'], 'url_final': 'https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/x/apply',
            'detail': 'acme.wd5.myworkdayjobs.com emailed you a link to verify the new account: open it, then press Apply again'}
    qid = _ready_item(st, pid, 'Acme', 80, attempt=wait)
    other = _ready_item(st, pid, 'Globex', 80, attempt=dict(wait, url_final='https://globex.wd1.myworkdayjobs.com/x', detail='needs your answer'))
    opened = []
    monkeypatch.setattr(server.apex_apply, 'open_link', lambda url, timeout=90: opened.append(url) or ({'url': 'https://acme.wd5.myworkdayjobs.com/Careers/login/ok', 'ok': True}, ''))
    link = 'https://acme.wd5.myworkdayjobs.com/Careers/activate/abc123XYZ/?redirect=%2Fjob'
    mails = [{'from': 'Acme <acme@otp.workday.com>', 'subject': 'Verify your candidate account', 'date': 'd0',
              'body': 'https://acme.wd5.myworkdayjobs.com/Careers/activate/abc123XYZ/?redirect=https://evil.example'},
             {'from': 'hr@acme-careers.example', 'subject': 'Verify your candidate account', 'date': 'd3',
              'body': 'https://acme.wd5.myworkdayjobs.com/Careers/activate/forged1/'},
             {'from': 'acme@otp.workday.com', 'subject': 'Verify your candidate account', 'date': 'd1',
              'body': f'Click http://evil.example/activate/abc123 or this link {link} The link will expire after 24 hours.'},
             {'from': 'globex@otp.workday.com', 'subject': 'Verify your candidate account', 'date': 'd2',
              'body': 'https://globex.wd1.myworkdayjobs.com/Ext/activate/zzz999/'}]
    r = server.read_replies(fetch=lambda: mails)
    assert opened == ['https://acme.wd5.myworkdayjobs.com/Careers/activate/abc123XYZ/'], 'a redirect off the site is dropped'
    opened.clear()
    for i in (qid,):
        st.update_queue_item(i, kit=dict(st.get_queue_item(i)['kit'], attempt=wait))
    r = server.read_replies(fetch=lambda: mails[1:])
    assert opened == [link], 'only the activation link from Workday, for a site APEX waits on; a lookalike sender is ignored'
    assert r['verified'] == 1 and 'attempt' not in st.get_queue_item(qid)['kit'], 'lined up to apply again'
    assert st.get_queue_item(other)['kit']['attempt']['detail'] == 'needs your answer'
    assert server.read_replies(fetch=lambda: mails)['verified'] == 0 and len(opened) == 1, 'opened once'


def test_a_page_that_moved_mid_read_waits_like_a_possibly_sent_form(server, db):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200, 'auto_submit': True})['id']
    moved = _ready_item(st, pid, 'Acme', 80, attempt={'status': 'error', 'missing': [],
                        'detail': 'Error: Locator.count: Execution context was destroyed, most likely because of a navigation'})
    broken = _ready_item(st, pid, 'Globex', 80, attempt={'status': 'error', 'missing': [], 'detail': 'KeyError: name'})
    for q in (moved, broken):
        k = st.get_queue_item(q)['kit']
        st.update_queue_item(q, kit=dict(k, requeued=server.APPLY_REV))     # this release already tried each once
    server.requeue_stalled(pid)
    assert st.get_queue_item(moved)['kit']['attempt']['status'] == 'error', 'no mailbox read: the move may have been the Submit'
    server.requeue_stalled(pid, force=True)
    assert 'attempt' not in st.get_queue_item(moved)['kit'], 'the person can send it again'
    assert 'attempt' not in st.get_queue_item(broken)['kit'], 'force retries everything not waiting on a person'


def test_a_long_scraped_field_is_shortened_not_a_failed_scan(server, db):
    st = db
    pid = st.save_profile({'name': 'Me', 'targets': 'AI Engineer', 'base_resume': 'x' * 200})['id']
    far = '; '.join(f'City {i}, Country' for i in range(40))
    n = st.add_queue_items(pid, [{'title': 'AI Engineer', 'company': 'Acme', 'location': far, 'url': 'https://x.test/1', 'salary': '$' * 300},
                                 {'title': 'ML Engineer', 'company': 'Acme', 'location': 'Austin, TX', 'url': 'https://x.test/2'}])
    assert n == 2, '2026-12-11: one Workday posting open in 30 cities failed the whole scan'
    loc = next(i for i in st.list_queue(pid) if i['title'] == 'AI Engineer')['location']
    assert len(loc) == 200 and loc.endswith('…')


def test_a_posting_open_only_in_several_countries_abroad_is_foreign(server):
    f = server.foreign_remote
    assert f('Netherlands, Remote; Germany, Remote; France, Remote'), '2026-12-11: NVIDIA, proposed because the list ended in "Remote"'
    assert not f('US, CA, Santa Clara; US, Remote')
    assert not f('Toronto, Canada; Remote')
    assert not f('Munich; Austin, TX and 3 more')
    assert not f('Remote') and f('Remote - Brazil')
