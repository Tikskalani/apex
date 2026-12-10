"""What the agent must never do on a form: treat a job board's alert box as an application, press a
report/share/alert button as Submit, or give up when the employer's own careers page has the job."""

import pytest

import apex_apply

CONTACT = {'name': 'Jo Rivera', 'email': 'jo@example.com', 'phone': '555-0100', 'location': 'Houston, TX'}
ALERT_PAGE = """<!doctype html><html><body><h1>Staff ML Engineer at Fute</h1>
  <form onsubmit="event.preventDefault(); window.ALERT_CREATED = 1">
    <label for="e">Email</label><input id="e" type="email"><label for="k">Keywords</label><input id="k" value="ml engineer">
    <label for="l">Location</label><input id="l" value="Houston"><label for="f">Frequency</label><select id="f"><option>Daily</option></select>
    <button type="submit">Create alert</button></form>
  <button onclick="window.REPORTED = 1">Report this listing</button>
  <a href="APPLY_HREF">Apply on company website</a>
</body></html>"""
APP_PAGE = """<!doctype html><html><body><h1>Staff ML Engineer</h1>
  <button onclick="window.REPORTED = 1">Report job</button>
  <form onsubmit="event.preventDefault(); window.SUBMITTED = 1; document.body.innerHTML = '<p>Thank you for applying!</p>'">
    <label for="fn">First Name*</label><input id="fn" required><label for="ln">Last Name*</label><input id="ln" required>
    <label for="em">Email*</label><input id="em" type="email" required><label for="cv">Resume</label><input id="cv" type="file">
    <button type="button" onclick="window.SAVED = 1">Save job</button>
    <button type="submit">Submit application</button></form>
</body></html>"""
CAREERS_PAGE = """<!doctype html><html><body><h1>Careers at Fute</h1>
  <a href="/nope">About us and our mission</a><a href="APP_HREF">Staff Machine Learning Engineer - Houston</a><a href="/x">Account Executive, Enterprise</a>
</body></html>"""


@pytest.fixture
def pg(browser):
    page = browser.new_page()
    yield page
    page.close()


def test_aggregator_hosts_are_never_application_forms():
    assert apex_apply.is_aggregator('https://us.trabajo.org/job-1') and apex_apply.is_aggregator('https://www.jobleads.com/us/job/x')
    assert apex_apply.is_aggregator('https://us.jobrapido.com/jobpreview/1') and not apex_apply.is_aggregator('https://jobs.ashbyhq.com/a/b')
    assert not apex_apply.is_aggregator('https://searchcareers.caci.com/careers/apply?pid=1')


def test_an_alert_form_is_not_an_application_and_no_wrong_button_is_pressed(pg, tmp_path):
    (tmp_path / 'alert.html').write_text(ALERT_PAGE.replace('APPLY_HREF', 'app.html'), encoding='utf-8')
    (tmp_path / 'app.html').write_text(APP_PAGE, encoding='utf-8')
    pg.goto((tmp_path / 'alert.html').as_uri())
    assert apex_apply.is_application_form(pg) is False
    assert apex_apply._submit_button(pg) is None or 'Report' not in apex_apply._submit_button(pg).inner_text()
    # the Apply link leads to the real form; nothing on the alert page was touched
    page = apex_apply.reach_form(pg, (tmp_path / 'alert.html').as_uri())
    assert page.url.endswith('app.html') and apex_apply.is_application_form(page) is True
    pdf = tmp_path / 'r.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    r = apex_apply.fill_form(page, page.url, str(pdf), '', CONTACT, {}, ask=None, do_submit=True)
    assert r['status'] == 'submitted', r
    assert page.evaluate('[window.SUBMITTED, window.REPORTED, window.SAVED]') == [1, None, None], "only the form's Submit was pressed"


def test_report_and_save_buttons_are_never_submit(pg, tmp_path):
    (tmp_path / 'app.html').write_text(APP_PAGE.replace('<button type="submit">Submit application</button>', ''), encoding='utf-8')
    pg.goto((tmp_path / 'app.html').as_uri())
    assert apex_apply._submit_button(pg) is None
    status, detail = apex_apply.submit(pg)
    assert status == 'invalid' and pg.evaluate('[window.REPORTED, window.SAVED]') == [None, None]


def test_the_job_is_found_on_the_employers_careers_page(pg, tmp_path):
    (tmp_path / 'careers.html').write_text(CAREERS_PAGE.replace('APP_HREF', 'app.html'), encoding='utf-8')
    (tmp_path / 'app.html').write_text(APP_PAGE, encoding='utf-8')
    found = apex_apply.find_on_careers_site(pg, (tmp_path / 'careers.html').as_uri(), 'Staff ML Engineer')
    assert found is not None and found.url.endswith('app.html')
    assert apex_apply.find_on_careers_site(pg, (tmp_path / 'careers.html').as_uri(), 'Chief Financial Officer') is None


def test_cookie_banner_is_declined_before_the_form(pg, tmp_path):
    html = APP_PAGE.replace('<h1>', '<div id="cc" style="position:fixed;inset:0;background:#fff"><p>We use cookies</p>'
                            '<button onclick="window.ACCEPTED=1;cc.remove()">Accept all</button><button onclick="window.DECLINED=1;cc.remove()">Reject all</button></div><h1>')
    (tmp_path / 'app.html').write_text(html, encoding='utf-8')
    page = apex_apply.reach_form(pg, (tmp_path / 'app.html').as_uri())
    assert page.evaluate('[window.DECLINED, window.ACCEPTED]') == [1, None]
    assert apex_apply.is_application_form(page)


def test_citizenship_clearance_government_and_source_answers():
    C = dict(CONTACT, source='Job board')
    q = lambda label, opts: {'label': label, 'kind': 'combobox', 'options': opts, 'required': True}
    a = {'us_person': 'Yes', 'clearance': 'None', 'gov_employee': 'Never'}
    assert apex_apply.decide(q('Are you a U.S. Person? This includes a U.S. Citizen.', ['Yes', 'No']), a, C) == 'Yes'
    assert apex_apply.decide(q('Do you currently possess an active security clearance?', ['Yes', 'No']), a, C) == 'No'
    assert apex_apply.decide(q('If you currently possess an active security clearance, which agency sponsored the clearance?',
                               ['I do not possess an active security clearance.', 'DOD', 'CIA']), a, C) == 'I do not possess an active security clearance.'
    assert apex_apply.decide(q('The below survey requests information so that CACI can fulfill its obligations (U.S. Government employment)',
                               ['I am currently employed by the U.S. Government.', 'I have never been employed by the U.S. Government.']), a, C) \
        == 'I have never been employed by the U.S. Government.'
    assert apex_apply.decide(q('Which job board?', []), {}, C) == 'Job board'
    assert apex_apply.decide(q('Are you a U.S. Person?', ['Yes', 'No']), {}, C) is None, 'not set: never guessed'
    assert apex_apply.decide(q('Security clearance level', ['None', 'Secret']), {'clearance': 'Secret'}, C) == 'Secret'


def test_which_job_board_uses_the_publisher_and_never_guesses():
    q = {'label': 'Which job board?', 'kind': 'combobox', 'required': True,
         'options': ['ClearanceJobs', 'Glassdoor', 'Handshake', 'Indeed', 'ZipRecruiter']}
    assert apex_apply.decide(q, {}, dict(CONTACT, source='Indeed')) == 'Indeed'
    assert apex_apply.decide(q, {}, dict(CONTACT, source='BeBee')) is None
    assert apex_apply.decide(dict(q, options=q['options'] + ['Other']), {}, dict(CONTACT, source='BeBee')) == 'Other'
    hear = {'label': 'How did you hear about us?', 'kind': 'select', 'required': True, 'options': ['LinkedIn', 'Indeed', 'Referral']}
    assert apex_apply.decide(hear, {}, dict(CONTACT, source='Indeed')) == 'Indeed'
    assert apex_apply.decide(hear, {}, dict(CONTACT, source='BeBee')) is None


def test_the_record_of_what_was_entered_and_submit_later(pg, tmp_path):
    (tmp_path / 'app.html').write_text(APP_PAGE, encoding='utf-8')
    pdf = tmp_path / 'r.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    page = apex_apply.reach_form(pg, (tmp_path / 'app.html').as_uri())
    r = apex_apply.fill_form(page, page.url, str(pdf), '', CONTACT, {}, ask=None, do_submit=False, shot_path=str(tmp_path / 'x_confirmation.png'))
    assert r['status'] == 'filled' and r['record']['first_name'] == 'Jo' and r['record']['email'] == 'jo@example.com' and r['record']['resume'] == 'r.pdf'
    assert (tmp_path / 'x_form.png').exists(), 'a picture of the filled form is kept before any Submit'
    assert page.evaluate('window.SUBMITTED') is None
    # review mode: a person presses Submit later, on the same open tab
    scope = apex_apply._form_scope(page)
    status, detail = apex_apply.submit(scope, str(tmp_path / 'x_confirmation.png'))
    assert status == 'submitted' and page.evaluate('window.SUBMITTED') == 1
    assert (tmp_path / 'x_confirmation.png').exists()


# ── Ashby's Yes / No buttons and class-marked required questions; the emailed security code ──
ASHBY_PAGE = """<!doctype html><html><body><h1>Lead Forward Deployed Engineer</h1>
  <form onsubmit="event.preventDefault();
      const yn = document.querySelector('[data-option][aria-pressed=true]');
      const rc = document.querySelector('input[name=rc]:checked');
      if (!yn || !rc) { document.getElementById('err').textContent = 'Missing entry for required field: Sponsorship'; return; }
      window.SENT = { sponsor: yn.dataset.option, consent: rc.value };
      document.body.innerHTML = '<p>Thank you for applying!</p>'">
    <label for="n">Full Name*</label><input id="n" required><label for="em">Email*</label><input id="em" type="email" required>
    <label for="cv">Resume</label><input id="cv" type="file">
    <div class="_fieldEntry_1 ashby-application-form-field-entry">
      <label class="_heading _required_f7 ashby-application-form-question-title" for="q1">Will you require company sponsorship now or in the future?</label>
      <div class="_container _yesno_1e3 ashby-application-form-input-yesno">
        <button type="button" data-option="yes" aria-pressed="false" onclick="press(this)">Yes</button>
        <button type="button" data-option="no" aria-pressed="false" onclick="press(this)">No</button>
        <input type="checkbox" tabindex="-1" name="q1"></div></div>
    <fieldset class="_fieldEntry_1 ashby-application-form-input-radio-group">
      <label class="_heading _required_f7 ashby-application-form-question-title">Interview Recording Consent</label>
      <div><input type="radio" id="r0" name="rc" value="yes"><label for="r0">Yes, I consent to be recorded</label></div>
      <div><input type="radio" id="r1" name="rc" value="out"><label for="r1">Opt out of recording</label></div></fieldset>
    <p id="err" role="alert"></p>
    <button type="submit">Submit Application</button></form>
  <script>function press(b) { b.parentElement.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b)); }</script>
</body></html>"""
CODE_PAGE = """<!doctype html><html><body><h1>Machine Learning Engineer II</h1>
  <form onsubmit="event.preventDefault(); go()">
    <label for="fn">First Name*</label><input id="fn" required><label for="ln">Last Name*</label><input id="ln" required>
    <label for="em">Email*</label><input id="em" type="email" required><label for="cv">Resume</label><input id="cv" type="file">
    <div id="sec" style="display:none"><p>Enter the 8-character security code we emailed you, then resubmit.</p>
      <span id="boxes"></span></div>
    <button type="submit">Submit application</button></form>
  <script>
    function go() {
      const sec = document.getElementById('sec');
      if (sec.style.display === 'none') {
        sec.style.display = 'block';
        for (let i = 0; i < 8; i++) { const b = document.createElement('input'); b.id = 'security-input-' + i; b.maxLength = 1; document.getElementById('boxes').appendChild(b); }
        return;
      }
      const code = [...document.querySelectorAll('[id^=security-input]')].map(b => b.value).join('');
      if (code !== 'nIFLfjy3') return;
      setTimeout(() => { window.CODE = code; document.body.innerHTML = '<p>Thank you for applying.</p>'; }, 2500);   // the real site takes seconds
    }
  </script>
</body></html>"""


def test_yes_no_buttons_and_class_marked_required_questions(pg, tmp_path):
    (tmp_path / 'ashby.html').write_text(ASHBY_PAGE, encoding='utf-8')
    pdf = tmp_path / 'r.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    page = apex_apply.reach_form(pg, (tmp_path / 'ashby.html').as_uri())
    qs = {q['label']: q for q in page.evaluate(apex_apply._EXTRACT)}
    yn = qs['Will you require company sponsorship now or in the future?']
    assert (yn['kind'], yn['options'], yn['required']) == ('buttons', ['Yes', 'No'], True)
    assert qs['Interview Recording Consent']['required'] is True, 'the required marker is a class on the title'
    # Without the person's answer on being recorded nothing is submitted, and the question comes back with its choices.
    r = apex_apply.fill_form(page, page.url, str(pdf), '', CONTACT, {'sponsorship': 'No'}, ask=None, do_submit=True)
    assert r['status'] == 'needs_you' and r['missing'] == ['Interview Recording Consent'], r
    assert r['record']['?']['Interview Recording Consent']['options'] == ['Yes, I consent to be recorded', 'Opt out of recording']
    assert r['record']['Will you require company sponsorship now or in the future?'] == 'No'
    assert page.evaluate('window.SENT') is None
    # Answered once in APEX, it is used from then on.
    page = apex_apply.reach_form(pg, (tmp_path / 'ashby.html').as_uri())
    answers = {'sponsorship': 'No', 'custom': {'interview recording consent': 'Opt out of recording'}}
    r = apex_apply.fill_form(page, page.url, str(pdf), '', CONTACT, answers, ask=None, do_submit=True)
    assert r['status'] == 'submitted', r
    assert '?' not in r['record']


def test_an_emailed_security_code_is_a_step_not_a_dead_end(pg, tmp_path):
    (tmp_path / 'code.html').write_text(CODE_PAGE, encoding='utf-8')
    pdf = tmp_path / 'r.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    page = apex_apply.reach_form(pg, (tmp_path / 'code.html').as_uri())
    r = apex_apply.fill_form(page, page.url, str(pdf), '', CONTACT, {}, ask=None, do_submit=True)
    assert r['status'] == 'code' and 'security code' in r['detail'], r
    boxes = apex_apply._code_boxes(page)
    assert len(boxes) == 8
    for box, ch in zip(boxes, 'WRONG123'):
        box.fill(ch)
    status, detail = apex_apply.submit(page, wait=4, after_code=True)
    assert status == 'code' and 'not accepted' in detail, 'a wrong code: the site still asks'
    for box, ch in zip(boxes, 'nIFLfjy3'):
        box.fill(ch)
    status, _detail = apex_apply.submit(page, str(tmp_path / 'x_confirmation.png'), after_code=True)
    assert status == 'submitted', 'the boxes are still showing while the site takes the application: that is not "waiting on a code"'
    assert (tmp_path / 'x_confirmation.png').exists()


def test_a_closed_posting_is_reported_as_closed_not_as_a_question(pg, browser, tmp_path):
    (tmp_path / 'gone.html').write_text('<!doctype html><html><body><h1>Careers</h1>'
                                        '<p>Sorry, this position has been filled. See our other open roles.</p></body></html>', encoding='utf-8')
    pdf = tmp_path / 'r.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    r = apex_apply.fill_form(pg, (tmp_path / 'gone.html').as_uri(), str(pdf), '', CONTACT, {}, ask=None, do_submit=True)
    assert r['status'] == 'closed' and 'position has been filled' in r['detail'] and r['missing'] == [], r
    # an open form that merely mentions closing dates is still a form
    (tmp_path / 'app.html').write_text(APP_PAGE.replace('<h1>Staff ML Engineer</h1>', '<h1>Staff ML Engineer</h1><p>Applications are reviewed weekly.</p>'),
                                       encoding='utf-8')
    page = apex_apply.reach_form(browser.new_page(), (tmp_path / "app.html").as_uri())
    assert apex_apply.closed_posting(page) == ''
    page.close()
