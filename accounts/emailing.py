"""Every email Graam Factory sends goes through here, so each one carries the same branded design.

`send_branded_email` builds an HTML message (logo header, bold heading, a button or a big code block, a details table
and a footer with the support address) and a plain-text twin for clients that do not show HTML. The design is plain
tables with inline styles, which is what mail programs render reliably.
"""
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils import timezone

SUPPORT_EMAIL = 'support@graamfactory.com'


def asset_url(path):
    """A full web address for a static file, because mail programs cannot load relative ones."""
    return f'{settings.URL_SCHEME}://www.{settings.PARENT_HOST}{static(path)}'


def _text(name, heading, lines, button, code, code_note, details, note):
    out = [f'Hello {name},', '', heading, '']
    for line in lines:
        out += [line, '']
    if code:
        out += [f'{code_note or "Your code is"} {code}', '']
    for label, value in details or []:
        out.append(f'{label}: {value}')
    if details:
        out.append('')
    if button:
        out += [f'{button[0]}:', button[1], '']
    if note:
        out += [note, '']
    out += ['Graam Factory. Bharat for the globe.', f'Need help? Write to {SUPPORT_EMAIL}']
    return '\n'.join(out)


def send_branded_email(to, subject, *, name='', heading, lines=(), button=None, code=None, code_note='',
                       code_caption='Your confirmation code', code_hint='', details=None, note='', preheader=''):
    """Send one branded email.

    heading: the big line under the logo. lines: paragraphs. button: (label, url) or None. code: a one-time code shown in a
    large block (`code_caption` above it, `code_hint` such as "Valid for 30 seconds" under it, and `code_note` as the sentence
    that introduces it in the plain-text twin).
    details: [(label, value)] shown as a small table. note: a small print line above the footer.
    """
    name = name or 'there'
    context = {
        'name': name, 'heading': heading, 'lines': list(lines), 'button': button, 'code': code, 'code_hint': code_hint,
        'code_caption': code_caption, 'details': details or [], 'note': note,
        'preheader': preheader or heading, 'logo_url': asset_url('images/seller-login/logo.png'),
        'support_email': SUPPORT_EMAIL, 'year': timezone.now().year,
    }
    text = _text(name, heading, context['lines'], button, code, code_note, details, note)
    message = EmailMultiAlternatives(subject, text, None, [to], reply_to=[SUPPORT_EMAIL])
    message.attach_alternative(render_to_string('email/branded.html', context), 'text/html')
    message.send()
