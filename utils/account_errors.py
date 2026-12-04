"""Общие признаки ошибок аккаунта, при которых смена прокси не поможет."""


def account_error_status(error: str) -> str:
    text = ' '.join((error or '').lower().replace('ё', 'е').split())
    if any(marker in text for marker in (
        'account_banned', 'account_locked', 'account is locked', 'account is banned',
        'учетная запись заблокирована', 'аккаунт заблокирован',
        'пользователь заблокирован', 'аккаунт забанен',
    )):
        return 'banned'
    if 'account_not_activated' in text:
        return 'unactivated'
    if any(marker in text for marker in (
        'invalid credentials', 'wrong password', 'bad password', 'login failed',
        'authorization failed', 'authentication failed', 'неверный пароль',
        'неверная почта', 'неправильный пароль', 'неверный логин',
        'неверный email', 'неверный e-mail', 'неверный адрес',
    )):
        return 'error'
    return ''
