"""apex_apply on local copies of the common application forms: it fills them, answers the screening
questions, and submits only when asked and nothing required is left."""
import pytest

import apex_apply

CONTACT = {'name': 'Jo Rivera, DPT', 'email': 'jo@example.com', 'phone': '555-0100',
           'linkedin': 'https://linkedin.com/in/jo', 'github': 'https://github.com/jo', 'location': 'Austin, TX'}
LETTER = 'Dear team, I would like to apply.'

FORMS = {
    'greenhouse': """<form onsubmit="window.SUBMITTED=1;return false">
      <input id="first_name"><input id="last_name"><input id="email" type="email"><input id="phone" type="tel">
      <label>Resume/CV <input id="resume" type="file"></label>
      <textarea id="cover_letter_text"></textarea>
      <label>LinkedIn Profile <input id="job_application_answers_attributes_0_text_value" name="linkedin_url"></label>
      <button type="submit">Submit application</button></form>""",
    'lever': """<form onsubmit="window.SUBMITTED=1;return false">
      <input name="name"><input name="email"><input name="phone">
      <input name="urls[LinkedIn]"><input name="urls[GitHub]">
      <label>Resume/CV <input name="resume" type="file"></label>
      <textarea name="comments"></textarea><button type="submit">Submit</button></form>""",
    'ashby': """<form onsubmit="window.SUBMITTED=1;return false">
      <input name="_systemfield_name"><input name="_systemfield_email"><input name="_systemfield_phone">
      <div><span>Resume</span><input id="_systemfield_resume" type="file"></div>
      <button type="submit">Submit Application</button></form>""",
    'labels': """<form onsubmit="window.SUBMITTED=1;return false">
      <label for="a">First name</label><input id="a"><label for="b">Last name</label><input id="b">
      <label for="c">Email address</label><input id="c"><label for="d">Mobile phone</label><input id="d">
      <label for="e">Upload your CV</label><input id="e" type="file">
      <button type="submit">Send</button></form>""",
}


@pytest.fixture
def browser_page(browser):          # the session's browser: a second Playwright cannot run beside it
    page = browser.new_page()
    yield page
    page.close()


@pytest.mark.parametrize('kind', list(FORMS))
def test_fills_the_form_and_submits_only_when_asked(browser_page, tmp_path, kind):
    page = browser_page
    html = tmp_path / f'{kind}.html'
    html.write_text(f'<!doctype html><html><body>{FORMS[kind]}</body></html>', encoding='utf-8')
    pdf = tmp_path / 'Jo_Rivera_Resume.pdf'
    pdf.write_bytes(b'%PDF-1.4\n%fake\n')
    r = apex_apply.fill_form(page, html.as_uri(), str(pdf), LETTER, CONTACT)
    filled = r['filled']
    assert r['status'] == 'filled'
    assert page.evaluate('window.SUBMITTED') is None, 'never submits'
    vals = page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('input:not([type=file]), textarea')]
        .map(e => [e.id || e.name, e.value]))""")
    files = page.evaluate("""() => [...document.querySelectorAll('input[type=file]')].map(e => e.files.length)""")
    assert 'jo@example.com' in vals.values() and '555-0100' in vals.values(), vals
    if kind in ('greenhouse', 'labels'):
        assert 'Jo' in vals.values() and 'Rivera' in vals.values(), 'credentials (DPT) left out of the name'
    else:
        assert 'Jo Rivera' in vals.values(), vals
    assert files[0] == 1 and 'resume' in filled, (files, filled)
    if kind in ('greenhouse', 'lever'):
        assert LETTER in vals.values() and 'cover_letter' in filled
    if kind == 'lever':
        assert vals['urls[LinkedIn]'] == CONTACT['linkedin'] and vals['urls[GitHub]'] == CONTACT['github']
    assert page.locator('text=APEX filled this application').count() == 1


def test_board_and_form_urls():
    assert apex_apply.board('https://job-boards.greenhouse.io/anthropic/jobs/123') == 'greenhouse'
    assert apex_apply.form_url('https://jobs.lever.co/spotify/abc') == 'https://jobs.lever.co/spotify/abc/apply'
    assert apex_apply.form_url('https://jobs.ashbyhq.com/openai/xyz?src=1') == 'https://jobs.ashbyhq.com/openai/xyz/application'
    assert apex_apply.form_url('https://example.com/jobs/1') == 'https://example.com/jobs/1'
    assert apex_apply.split_name('Maya Brooks, PT, DPT') == ('Maya', 'Brooks')


ANSWERS = {'authorized': 'Yes', 'sponsorship': 'No', 'city': 'Houston', 'state': 'Texas'}
FULL = """<form id="f" onsubmit="event.preventDefault(); window.SUBMITTED = 1;
      document.body.innerHTML = '<h1>Thank you for applying! Your application has been received.</h1>'">
  <label for="fn">First Name*</label><input id="fn" required>
  <label for="ln">Last Name*</label><input id="ln" required>
  <label for="em">Email*</label><input id="em" type="email" required>
  <label for="cv">Resume/CV</label><input id="cv" type="file">
  <label for="auth">Are you legally authorized to work in the United States?*</label>
  <select id="auth" required><option value="">Select...</option><option>Yes</option><option>No</option></select>
  <fieldset><legend>Will you now or in the future require visa sponsorship?*</legend>
    <label><input type="radio" name="sp" value="y" required> Yes</label><label><input type="radio" name="sp" value="n"> No</label></fieldset>
  <label for="g">Gender</label><select id="g"><option>Select...</option><option>Male</option><option>Female</option>
    <option>I prefer not to answer</option></select>
  <label for="why">Why do you want to work here?*</label><textarea id="why" required></textarea>
  <label><input type="checkbox" id="ok" required> I certify that the information I provided is accurate and complete*</label>
  <label><input type="checkbox" id="sms"> Yes, send me text messages about jobs</label>
  EXTRA
  <button type="submit">Submit application</button></form>"""


def _form(tmp_path, extra=''):
    html = tmp_path / 'full.html'
    html.write_text(f'<!doctype html><html><body>{FULL.replace("EXTRA", extra)}</body></html>', encoding='utf-8')
    pdf = tmp_path / 'Jo_Rivera_Resume.pdf'
    pdf.write_bytes(b'%PDF-1.4\n%fake\n')
    return html.as_uri(), str(pdf)


def test_answers_every_question_and_submits(browser_page, tmp_path):
    page = browser_page
    url, pdf = _form(tmp_path)
    asked = []
    r = apex_apply.fill_form(page, url, pdf, LETTER, CONTACT, ANSWERS,
                             ask=lambda q, opts: asked.append(q) or 'Your RAG work matches what I have built.',
                             do_submit=True, shot_path=str(tmp_path / 'confirm.png'))
    assert r['status'] == 'submitted' and 'application has been received' in r['detail'], r
    assert asked == ['Why do you want to work here?*'], 'only the free-text question goes to the model'
    assert (tmp_path / 'confirm.png').exists(), 'a screenshot of the confirmation is kept'


def test_never_submits_with_a_required_question_unanswered(browser_page, tmp_path):
    page = browser_page
    url, pdf = _form(tmp_path, '<label for="yrs">Years of Kubernetes in production*</label><input id="yrs" required>')
    r = apex_apply.fill_form(page, url, pdf, LETTER, CONTACT, ANSWERS, ask=lambda q, opts: None, do_submit=True)
    assert r['status'] == 'needs_you' and page.evaluate('window.SUBMITTED') is None
    assert any('Kubernetes' in m for m in r['missing']) and any('Why do you want' in m for m in r['missing'])
    vals = page.evaluate("""() => ({auth: document.getElementById('auth').value, g: document.getElementById('g').value,
        sp: (document.querySelector('input[name=sp]:checked') || {}).value, ok: document.getElementById('ok').checked,
        sms: document.getElementById('sms').checked})""")
    assert vals == {'auth': 'Yes', 'g': 'I prefer not to answer', 'sp': 'n', 'ok': True, 'sms': False}, vals


def test_factual_answers_are_never_guessed():
    q = {'label': 'Are you legally authorized to work in the US?*', 'kind': 'select', 'options': ['Yes', 'No'], 'required': True}
    assert apex_apply.decide(q, {}, CONTACT, ask=lambda *a: 'Yes') is None, 'not set: left for the person, not asked'
    assert apex_apply.decide(q, {'authorized': 'No'}, CONTACT) == 'No'
    eeo = {'label': 'Veteran Status', 'kind': 'select', 'options': ['I am a veteran', 'I am not a veteran', 'I decline to self-identify']}
    assert apex_apply.decide(eeo, {}, CONTACT) == 'I decline to self-identify'
    assert apex_apply.decide(eeo, {'veteran': 'I am not a veteran'}, CONTACT) == 'I am not a veteran'
    co = {'label': 'Current/Most Recent Company Name', 'kind': 'text', 'options': [], 'required': True}
    assert apex_apply.decide(co, {}, dict(CONTACT, company='Acme')) == 'Acme'
    sms = {'label': 'Yes, I consent to receive text messages', 'kind': 'checkbox', 'options': ['Yes'], 'required': False}
    assert apex_apply.decide(sms, {}, CONTACT) is None, 'optional opt-ins stay unticked'


def test_company_career_pages_open_the_greenhouse_form():
    # The embed needs the board's name ("for="): a token alone opens nothing. The careers page is
    # opened as it is; when it shows no Greenhouse frame the board is found by asking Greenhouse.
    url = 'https://www.samsara.com/company/careers/roles/8024110?gh_jid=8024110'
    assert apex_apply.form_url(url) == url
    asked = []
    probe = lambda slug, jid: asked.append((slug, jid)) or slug == 'samsara'
    assert apex_apply.greenhouse_embed(url, 'Samsara Inc.', probe) == \
        'https://job-boards.greenhouse.io/embed/job_app?for=samsara&token=8024110'
    assert asked == [('samsara', '8024110')]
    pin = 'https://www.pinterestcareers.com/jobs/?gh_jid=7697137'
    assert apex_apply.greenhouse_embed(pin, 'Pinterest', lambda s, j: s == 'pinterest').endswith('for=pinterest&token=7697137')
    assert apex_apply.greenhouse_embed(pin, 'Pinterest', lambda s, j: False) == '', 'no board has it: no guess'
    assert apex_apply.greenhouse_embed('https://acme.example/jobs/1', 'Acme', lambda s, j: True) == ''


def test_wrong_answers_real_forms_got_are_impossible_now():
    """Each of these was typed into a real form on 2026-12-08 (none was submitted)."""
    q = lambda label, kind='text', options=(): {'label': label, 'kind': kind, 'options': list(options), 'required': True}
    guess = lambda question, options: (options[0] if options else 'a model guess')
    a = {'authorized': 'Yes', 'sponsorship': 'No', 'start': 'Two weeks after an offer', 'hear': 'Job board'}
    both = q('Are you currently legally authorized to work in the country in which you are applying without sponsorship?*', 'select', ['Yes', 'No'])
    assert apex_apply.decide(both, a, CONTACT, guess) == 'Yes', 'it was answered No: the word sponsorship chose the sponsorship answer'
    assert apex_apply.decide(both, dict(a, sponsorship='Yes'), CONTACT, guess) == 'No'
    unclear = q('Are you authorized to work and what is your visa status?', 'select', ['Yes', 'No'])
    assert apex_apply.decide(unclear, a, CONTACT, guess) is None, 'both facts in one question with no clear reading: the person answers'
    assert apex_apply.decide(q('Do you currently hold a valid visa?', 'select', ['Yes', 'No']), a, CONTACT) is None
    assert apex_apply.decide(q('Will you require visa sponsorship?', 'select', ['Yes', 'No']), a, CONTACT) == 'No'
    for label in ('Start date year*', 'End date year*', 'End date month*', 'Start date month*', 'Discipline*', 'School*', 'GPA', 'Graduation year'):
        assert apex_apply.decide(q(label), a, CONTACT, guess) is None, label + ': history rows come from the profile or the person'
    assert apex_apply.decide(q('Earliest start date'), a, CONTACT) == 'Two weeks after an offer'
    edu = {'school': 'Houston Community College', 'major': 'Artificial Intelligence', 'education': "Associate's Degree"}
    assert apex_apply.decide(q('School*', 'combobox', ['Aalto University', 'Houston Community College']), edu, CONTACT, guess) == 'Houston Community College'
    assert apex_apply.decide(q('Discipline*', 'combobox', ['Education', 'Computer Science']), edu, CONTACT, guess) is None, 'not on the list: the person picks'
    assert apex_apply.decide(q('Degree*', 'combobox', ["Associate's Degree", "Bachelor's Degree"]), edu, CONTACT, guess) == "Associate's Degree"
    hear = q('How did you hear about this opportunity?*', 'select', ['School Alumni Job Board or LinkedIn Group', 'Referral', 'Other'])
    assert apex_apply.decide(hear, a, CONTACT) == 'Other', '"Job board" is not "School Alumni Job Board or LinkedIn Group"'
    assert apex_apply.decide(q('How did you hear about us?', 'select', ['Job Board', 'Referral']), a, CONTACT) == 'Job Board'


def test_two_questions_the_profile_answers_that_stopped_real_forms():
    q = lambda label, options: {'label': label, 'kind': 'combobox', 'options': list(options), 'required': True}
    a = {'authorized': 'Yes', 'sponsorship': 'No'}
    never = ['I have not previously been employed at Affirm', 'I have been employed at Affirm as a full-time employee',
             'I have been employed at Affirm as an intern', 'I have been employed at Affirm as a contractor']
    assert apex_apply.decide(q('Have you previously been employed at Affirm for any length of time?*', never), a, CONTACT) == never[0]
    assert apex_apply.decide(q('Have you previously worked here?', ['I have not', 'I never applied', 'Yes']), a, CONTACT) is None, 'two ways to say no: the person picks'
    spons = 'Will you now or in the future require immigration sponsorship by our company to attain or maintain your work authorization in the United States?*'
    assert apex_apply.decide(q(spons, ['Yes', 'No']), a, CONTACT) == 'No', 'it asks about sponsorship only'
    both = 'Are you currently legally authorized to work in the country in which this job is located and will not require sponsorship?*'
    assert apex_apply.decide(q(both, ['Yes', 'No']), a, CONTACT) is None, 'authorization first: still the one question about both facts'


def test_a_question_asking_whether_a_human_is_applying_is_never_answered():
    human = {'label': 'Which of the following best describes you?*', 'kind': 'select', 'required': True,
             'options': ['I am a human being', 'I am an AI agent or LLM acting for a candidate']}
    saved = {'custom': {apex_apply._norm(human['label']): 'I am a human being'}}
    asked = []
    assert apex_apply.decide(human, saved, CONTACT, ask=lambda *a: asked.append(a) or 'I am a human being') is None and asked == [], \
        'not by a rule, a saved answer or a model: it was answered "I am a human being" on a real form'
    assert apex_apply.asks_if_human('Are you a robot?') and apex_apply.asks_if_human('Please confirm you are not a robot')
    tools = ['I design or automate workflows with AI tools (e.g., building agents)', 'I use AI tools occasionally', 'I do not use AI tools']
    assert not apex_apply.asks_if_human('Which of the following best describes how you use AI tools today?*', tools)


def test_relocation_and_city_country_questions_from_the_second_audit():
    q = lambda label, kind='text', options=(): {'label': label, 'kind': kind, 'options': list(options), 'required': True}
    a = {'relocate': 'Yes', 'city': 'Houston', 'state': 'Texas'}
    yn = ['Yes', 'No']
    assert apex_apply.decide(q('Are you willing to relocate?', 'select', yn), a, CONTACT) == 'Yes'
    assert apex_apply.decide(q('Do you have plans to relocate within the next 12 months?*', 'select', yn), a, CONTACT) is None, \
        'willing to relocate is not planning to: it was answered Yes on a real form'
    assert apex_apply.decide(q('[Relocation] We will not provide relocation assistance for this role.', 'select', yn), a, CONTACT) is None
    both = q('What city and country will you be working from if you join our team?')
    assert apex_apply.decide(both, a, CONTACT) == 'Houston, Texas, United States', 'it got only "United States"'
    assert apex_apply.decide(q('Country*', 'select', ['United States', 'Canada']), a, CONTACT) == 'United States'


def test_questions_real_forms_asked_that_need_no_person():
    q = lambda label, kind, options, required=True: {'label': label, 'kind': kind, 'options': list(options), 'required': required}
    lgbt = q('Do you identify as a member of the LGBT2QIA+ community?*', 'select', ['Yes', 'No', 'I prefer not to answer'])
    assert apex_apply.decide(lgbt, {}, CONTACT) == 'I prefer not to answer'
    src = q('Where have you learned about Samsara? Select all that apply.*', 'checkbox', ['LinkedIn', 'Job board', 'Referral', 'Other'])
    assert apex_apply.decide(src, {}, CONTACT) in (['Job board'], 'Job board')
    ai = q('I understand that Coinbase may use AI tools to assist in the application and interview process. *', 'checkbox', ['I understand'])
    assert apex_apply.decide(ai, {}, CONTACT) == ['I understand']
    data = q('Processing of Personal Data*', 'select', ['I agree', 'I do not agree'])
    assert apex_apply.decide(data, {}, CONTACT) == 'I agree'
    assert apex_apply.decide(dict(ai, required=False), {}, CONTACT) is None, 'an optional acknowledgement stays unticked'
    official = q('Are you a current government official or were you a government official in the last five years?', 'select', ['Yes', 'No'])
    assert apex_apply.decide(official, {'gov_employee': 'Never'}, CONTACT) in (None, 'No')


def test_the_facts_forms_ask_most_come_from_the_profile():
    q = lambda label, kind='text', options=(): {'label': label, 'kind': kind, 'options': list(options), 'required': True}
    a = {'years_experience': '6', 'current_title': 'AI Engineer', 'education': "Bachelor's degree"}
    assert apex_apply.decide(q('How many years of experience do you have as a software engineer? *'), a, CONTACT) == '6'
    assert apex_apply.decide(q('Years of professional experience'), a, CONTACT) == '6'
    assert apex_apply.decide(q('How many years of experience do you have with Kubernetes?'), a, CONTACT) is None, \
        'total years never answers a question about one technology'
    assert apex_apply.decide(q('What is your current or most recent job title?*'), a, CONTACT) == 'AI Engineer'
    assert apex_apply.decide(q('Current/Most Recent Job Title'), a, dict(CONTACT, title='Founder')) == 'Founder', 'the resume wins when it has one'
    edu = q('Highest level of education', 'select', ["High school", "Bachelor's degree", "Master's degree"])
    assert apex_apply.decide(edu, a, CONTACT) == "Bachelor's degree"
    assert apex_apply.decide(q('How many years of experience do you have as a software engineer? *'), {}, CONTACT) is None


def test_answers_given_once_and_questions_that_only_sound_alike():
    hear = {'label': 'Have you built with Temporal? If so, would love to hear about it', 'kind': 'text', 'options': [], 'required': True}
    assert apex_apply.decide(hear, {}, CONTACT) is None, '"love to hear about it" is not "how did you hear about us"'
    src = {'label': 'How did you hear about Temporal?', 'kind': 'text', 'options': [], 'required': True}
    assert apex_apply.decide(src, {}, CONTACT) == 'Job board'
    custom = {'custom': {'how many years of experience do you have as a software engineer': '6',
                         'interview recording consent': 'Opt out of recording'}}
    yrs = {'label': 'How many years of experience do you have as a software engineer? *', 'kind': 'text', 'options': [], 'required': True}
    assert apex_apply.decide(yrs, {}, CONTACT) is None
    assert apex_apply.decide(yrs, custom, CONTACT) == '6'
    near = dict(yrs, label='How many years of experience do you have as a Software Engineer?')
    assert apex_apply.decide(near, custom, CONTACT) == '6'
    other = dict(yrs, label='How many years of experience do you have managing people?')
    assert apex_apply.decide(other, custom, CONTACT) is None, 'a different question is not answered from a similar one'
    rec = {'label': 'Interview Recording Consent', 'kind': 'radio', 'required': True,
           'options': ['Yes, I consent to be recorded', 'Opt out of recording']}
    assert apex_apply.decide(rec, {}, CONTACT) is None, 'being recorded is the person\'s call'
    assert apex_apply.decide(rec, custom, CONTACT) == 'Opt out of recording'
    yn = {'label': 'Will you require company sponsorship now or in the future?', 'kind': 'buttons', 'options': ['Yes', 'No'], 'required': True}
    assert apex_apply.decide(yn, {'sponsorship': 'No'}, CONTACT) == 'No'
