"""Имя скачиваемого файла и заголовок Content-Disposition.

Вынесено из routers/card_details_router.py, потому что ту же ошибку
повторяли другие выгрузки: значение заголовка Starlette кодирует в
latin-1, поэтому не-ASCII имя (кириллическое «ТН», «ВХ-501») роняло ответ
500 ещё на этапе сборки заголовка.

Правила:
* имя чистится от пути, кавычек и управляющих символов — иначе значение
  попадает в заголовок как есть (header injection) либо ломает его;
* в `filename=` кладётся ASCII-транслитерация, полное имя уходит в
  `filename*=UTF-8''…` (RFC 5987) — так его понимают браузеры.

Пример (аудит безопасности 27.12.2026): `GET /nakladnye/{id}/excel` отдавал
500 на КАЖДОЙ накладной, потому что doc_type — всегда кириллическое
«ТН»/«ТТН»/«УПД», а он подставлялся в имя файла сырым текстом.
"""

import contextlib
import re
import unicodedata
from urllib.parse import quote

MAX_DOWNLOAD_NAME_LEN = 120

# Управляющие символы, кавычка и разделители пути: имя не должно ни ломать
# заголовок, ни указывать на другой файл.
UNSAFE_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f"\\/:*?<>|]')


def sanitize_download_name(name: str) -> str:
    """Чистит имя файла для заголовка Content-Disposition.

    Старые вложения, импортированные из почты, могли сохранить имя сырой
    MIME-строкой (=?UTF-8?B?...?= с переводами строк). CRLF внутри имени
    ломает установку заголовка (header injection), и скачивание падает 500.

    FIX 2026-09-26: кроме переводов строк убираем путь (имя могло прийти
    как ``../../etc/passwd`` или с чужой Windows-разделителем), кавычки и
    прочие управляющие/служебные символы — иначе они либо ломают заголовок,
    либо подставляют в него произвольное значение filename.
    """
    if not name:
        return "attachment"
    if "=?" in name:
        with contextlib.suppress(Exception):
            from email.header import decode_header, make_header
            name = str(make_header(decode_header(name)))
    # Сначала разделители пути (в т.ч. и обратный слэш), потом — управляющие
    # символы: после basename в имени может остаться хвост вида "a\rb".
    name = name.replace("\\", "/").split("/")[-1]
    name = UNSAFE_NAME_CHARS.sub("_", name).strip(" .")
    name = name[:MAX_DOWNLOAD_NAME_LEN].strip(" .")
    return name or "attachment"


def content_disposition(filename: str) -> str:
    """Собрать Content-Disposition с ASCII-запасным именем и RFC 5987.

    Значения заголовков Starlette кодирует в latin-1, поэтому не-ASCII имя
    в filename= роняло ответ 500 ещё на этапе сборки заголовка. Имя
    уходит в ``filename*=UTF-8''…`` (RFC 5987), а в кавычках — безопасная
    ASCII-транслитерация, которую понимают старые клиенты.
    """
    ascii_fallback = unicodedata.normalize("NFKD", filename).encode(
        "ascii", "ignore"
    ).decode("ascii")
    ascii_fallback = re.sub(r"\s+", "_", ascii_fallback).strip("._") or "attachment"
    return (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )
