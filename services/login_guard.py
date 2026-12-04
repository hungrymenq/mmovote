"""Классификаторы ошибок входа и страницы голосования без глобальных блокировок."""


LOGIN_PAGE_MISSING = 'MMOTOP показал «Страница не найдена» вместо формы входа'
LOGIN_ACCESS_RESTRICTED = 'MMOTOP ограничил доступ к форме входа'
LOGIN_FORM_TIMEOUT = 'Таймаут: поле email не найдено (страница не загрузилась/заблокирована)'
LOGIN_SITE_ERRORS = (LOGIN_PAGE_MISSING, LOGIN_ACCESS_RESTRICTED)
VOTE_FORM_BLOCKED = 'MMOTOP требует ручную проверку или не открыл форму отправки'
VOTE_MANUAL_CHECK_REQUIRED = 'MMOTOP показал виджет ручной проверки на странице голосования'
VOTE_RESPONSE_UNKNOWN = 'MMOTOP не показал результат после нажатия; ожидается сверка истории'
VOTE_FORM_STOPS = (VOTE_FORM_BLOCKED, VOTE_MANUAL_CHECK_REQUIRED)


def login_page_error(title, headings, body=''):
    title = ' '.join((title or '').casefold().split())
    if 'just a moment' in title or 'cloudflare' in title or title == 'access denied':
        return LOGIN_ACCESS_RESTRICTED
    missing = ('страница не найдена', 'page not found', '404 not found')
    if any(' '.join(text.casefold().split()) in missing for text in (title, *headings)):
        return LOGIN_PAGE_MISSING
    first_lines = ' '.join(body.casefold().split())
    if any(first_lines == marker or first_lines.startswith(marker + ' ') for marker in missing):
        return LOGIN_PAGE_MISSING
    return ''
